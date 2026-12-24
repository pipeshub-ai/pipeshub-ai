"""Taskade connector: projects, with their tasks and task notes, from the Taskade REST API v1.

One user's personal access token reads that user's workspaces, so the connector is personal: only its creator
reaches what it syncs. Each project is one Markdown record under its workspace or folder.

The API has no updated-since filter and returns no edit times, so every run lists every project in scope and
reads its tasks; the revision is a hash of the project's content, so an unchanged project is not indexed again.
"""

import asyncio
import weakref
from collections import OrderedDict
from collections.abc import Awaitable
from io import BytesIO
from logging import Logger
from typing import TYPE_CHECKING, Any, Optional

import httpx
from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AppGroups,
    Connectors,
    MimeTypes,
    OriginTypes,
    PermissionModel,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectionCheckResult,
    ConnectorInitError,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    map_source_status,
    not_found_at_source,
    to_stream_error,
)
from app.connectors.core.constants import IconPaths
from app.connectors.core.registry.auth_builder import AuthBuilder, AuthType
from app.connectors.core.registry.connector_builder import (
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    CustomField,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterOption,
    FilterOptionsResponse,
    FilterType,
    IndexingFilterKey,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.taskade.common.apps import TaskadeApp
from app.connectors.sources.taskade.content import content_revision, project_markdown
from app.connectors.utils.record_ids import new_record_id
from app.models.entities import (
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.services.notification.types import NotificationSeverity, NotificationType
from app.sources.client.taskade.taskade import TaskadeClient, TaskadeTokenConfig
from app.sources.external.taskade.taskade import TaskadeDataSource, TaskadeResponse
from app.utils.api_call import ApiCallError
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.models.permission import Permission

TASKADE_PROJECT_URL = "https://www.taskade.com/d/{project_id}"
# Records written to the processor in one call.
_BATCH_SIZE = 20
# Containers and projects named in a notification; the rest are counted.
_MAX_NAMED = 5
# The Markdown a sync keeps for indexing to stream: the largest project it keeps, and the total.
_CACHE_MAX_BYTES = 2 * 1024 * 1024
_CACHE_TOTAL_BYTES = 64 * 1024 * 1024

CONNECTOR_TASKADE_INFO = (
    "Only you can search the content synced by this connector. It reads the workspaces, folders and projects "
    "your personal access token can read, and never writes to Taskade. Taskade has no filter for recently "
    "changed projects, so each sync reads every project in scope, with one extra request for each task when "
    "task notes are included."
)


class TaskadeSourceError(ApiCallError):
    """A Taskade API call that failed: the operation, the object and the vendor's own error."""

    def __init__(self, operation: str, response: TaskadeResponse) -> None:
        retry_after: float | None = None
        try:
            retry_after = float(response.retry_after) if response.retry_after else None
        except ValueError:
            retry_after = None
        super().__init__(f"{operation} failed: {response.describe()}", status_code=response.status,
                         retry_after_seconds=retry_after)
        self.response = response


def _brief(response: TaskadeResponse) -> str:
    """The vendor's error code and status only, for text a user sees."""
    return f"{response.code or 'no error code'}, HTTP {response.status}"


@ConnectorBuilder("Taskade")\
    .in_group(AppGroups.TASKADE.value)\
    .with_supported_auth_types("API_TOKEN")\
    .with_description("Sync projects, their tasks and task notes from your Taskade workspaces")\
    .with_categories(["Knowledge Management", "Project Management"])\
    .with_scopes([ConnectorScope.PERSONAL.value])\
    .with_permission_model(PermissionModel.APP_LEVEL)\
    .with_resilience_config(
        rate_limit=0.5,  # Taskade allows 30 to 40 requests per minute for each IP address
        max_retries=3,
        base_delay=2.0,
        max_delay=60.0,
    )\
    .with_auth([
        AuthBuilder.type(AuthType.API_TOKEN).fields([
            CommonFields.api_token("Taskade Personal Access Token", "tskdp_..."),
        ])
    ])\
    .with_info(CONNECTOR_TASKADE_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.TASKADE.value))
        .with_realtime_support(False)
        .add_documentation_link(DocumentationLink(
            "Taskade REST API",
            "https://www.taskade.com/api/documentation/v1",
            "setup",
        ))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(False)
        .add_sync_custom_field(CustomField(
            name="include_task_notes",
            display_name="Include Task Notes",
            field_type="BOOLEAN",
            required=False,
            default_value="true",
            description="Read the note of every task. This needs one request for each task, so a large "
                        "workspace syncs more slowly.",
        ))
        .add_filter_field(FilterField(
            name=SyncFilterKey.SPACE_IDS.value,
            display_name="Workspaces",
            description="Limit the sync to these workspaces. Leave empty to sync every workspace the token can read.",
            filter_type=FilterType.LIST,
            category=FilterCategory.SYNC,
            default_value=[],
            option_source_type=OptionSourceType.DYNAMIC,
        ))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
    )\
    .build_decorator()
class TaskadeConnector(BaseConnector):
    """Personal Taskade connector.

    Permission model (APP_LEVEL): the creator's user-app relation is the gate. Workspace and folder record groups
    inherit from the app and carry no grant; project records carry no grant and inherit from their group. The
    token reads exactly what its owner can read in Taskade, and only the creator reaches it here.
    """

    def __init__(
        self,
        logger: Logger,
        data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
    ) -> None:
        super().__init__(
            TaskadeApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
        self.connector_name = Connectors.TASKADE
        self.client: Optional[TaskadeClient] = None
        self.data_source: Optional[TaskadeDataSource] = None
        self.include_task_notes = True
        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()
        self._complete = True
        self._skipped: list[str] = []
        self._token: Optional[str] = None
        self._retired_clients: list[TaskadeClient] = []
        # project id -> (record revision, Markdown to stream for it), built by the last sync or live read, so
        # indexing needs no second paced read of every task note. In memory and bounded by size; a miss reads
        # the project again.
        self._content_cache: OrderedDict[str, tuple[Optional[str], str]] = OrderedDict()
        self._cache_bytes = 0
        # project id -> reindexes asked for: a read that began before one is not kept for it.
        self._reindexes: dict[str, int] = {}
        # Projects streamed live at another revision than their record's; the next sync settles them.
        self._diverged: set[str] = set()
        # One live read per project at a time: a download retried after a stall waits for the read under way.
        self._stream_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    @classmethod
    async def create_connector(
        cls,
        logger: Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        data_entities_processor: DataSourceEntitiesProcessor,
        **kwargs: object,
    ) -> BaseConnector:
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

    # ------------------------------------------------------------------ setup

    async def init(self) -> bool:
        await self._build_data_source()
        await self._load_creator_email()
        return True

    async def _build_data_source(self) -> TaskadeDataSource:
        """The client for the saved token, read again on every call so a replaced token is used. The client is
        kept while the token is the same; one replaced by a new token is closed at cleanup, since a preview
        can still be reading through it."""
        try:
            client = await TaskadeClient.build_from_services(
                self.logger, self.config_service, self.connector_id, resilience=self.resilience
            )
        except ValueError as e:
            raise ConnectorInitError(f"{e}. Create a token in Taskade under Settings > API.") from e
        token = client.get_client().headers.get("Authorization")
        if self.client is not None and self.data_source is not None and token == self._token:
            return self.data_source
        if self.client is not None:
            self._retired_clients.append(self.client)
        self.client, self._token = client, token
        self.data_source = TaskadeDataSource(client)
        return self.data_source

    async def _load_settings(self) -> None:
        """Read the saved settings. A store that cannot be read raises: it never reads as "no filters"."""
        config = await self.config_service.get_config(
            f"/services/connectors/{self.connector_id}/config", raise_on_error=True
        ) or {}
        value = (config.get("sync") or {}).get("include_task_notes", True)
        self.include_task_notes = value.strip().lower() != "false" if isinstance(value, str) else bool(value)
        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, "taskade", self.connector_id, self.logger, strict=True
        )

    async def test_connection_and_access(self) -> bool:
        data_source = self.data_source or await self._build_data_source()
        response = await data_source.list_workspaces()
        if response.success:
            return True
        self.logger.error("Listing Taskade workspaces failed: %s", response.describe())
        if response.status == HttpStatusCode.UNAUTHORIZED.value:
            raise ConnectorInitError(
                f"Taskade rejected the personal access token ({_brief(response)}). "
                "Create a new token in Taskade under Settings > API."
            )
        if response.status == HttpStatusCode.FORBIDDEN.value:
            raise ConnectorInitError(f"The Taskade token cannot list workspaces ({_brief(response)}).")
        raise TaskadeSourceError("Listing Taskade workspaces", response)

    @classmethod
    async def check_connection(
        cls, auth_config: dict[str, Any], logger: Logger, *, public_only: bool = True
    ) -> ConnectionCheckResult:
        token = str((auth_config or {}).get("apiToken") or "").strip()
        if not token:
            return ConnectionCheckResult(success=False, message="Enter a Taskade personal access token.")
        client = TaskadeClient.build_with_config(TaskadeTokenConfig(token=token))
        try:
            response = await TaskadeDataSource(client).list_workspaces()
        finally:
            await client.get_client().close()
        if response.success:
            count = len(response.data.get("items") or [])
            return ConnectionCheckResult(success=True, message=f"Connected. The token can read {count} workspace(s).")
        logger.warning("Taskade connection check failed: %s", response.describe())
        if response.status == HttpStatusCode.UNAUTHORIZED.value:
            return ConnectionCheckResult(
                success=False, message=f"Taskade rejected the personal access token ({_brief(response)})."
            )
        raise TaskadeSourceError("Listing Taskade workspaces", response)

    # ------------------------------------------------------------------ sync

    def full_sync_coverage(self) -> FullSyncCoverage:
        """Incomplete when the run skipped a workspace, folder or project it could not read."""
        return FullSyncCoverage(complete=self._complete)

    async def run_sync(self) -> None:
        self._complete = True
        self._skipped = []
        await self._load_settings()
        data_source = await self._build_data_source()

        if not self.creator_email:
            await self._load_creator_email()
        # The creator's user-app link is the gate. Groups and records inherit from the app.
        await self.ensure_creator_user_app_relation()
        await self.withdraw_app_users_except_creator()

        workspaces = self._in_scope(await self._read_items(data_source.list_workspaces(), "Listing Taskade workspaces"))
        written = 0
        seen_projects: set[str] = set()
        for workspace in workspaces:
            written += await self._sync_workspace(data_source, workspace, seen_projects)

        if self._skipped:
            await self._notify_skipped()
        self.logger.info(
            "Taskade sync finished: %d projects written from %d workspaces, %d containers or projects skipped",
            written, len(workspaces), len(self._skipped),
        )

    async def run_incremental_sync(self) -> None:
        """Taskade has no change feed or updated-since filter: an incremental run is a full listing."""
        await self.run_sync()

    def _in_scope(self, workspaces: list[dict[str, Any]]) -> list[dict[str, Any]]:
        space_filter = self.sync_filters.get(SyncFilterKey.SPACE_IDS.value)
        if space_filter is None or space_filter.is_empty():
            return workspaces
        values = {str(value) for value in (space_filter.get_value() or [])}
        operator = space_filter.get_operator()
        exclude = getattr(operator, "value", operator) == "not_in"
        return [w for w in workspaces if (str(w.get("id")) in values) != exclude]

    async def _sync_workspace(
        self, data_source: TaskadeDataSource, workspace: dict[str, Any], seen_projects: set[str]
    ) -> int:
        workspace_id = str(workspace["id"])
        await self._write_group(workspace_id, workspace.get("name"), parent_id=None)
        try:
            folders = await self._read_items(
                data_source.list_workspace_folders(workspace_id), f"Listing the folders of workspace {workspace_id}"
            )
        except (TaskadeSourceError, httpx.TransportError) as e:
            await self._skip(f"workspace {workspace_id}", e)
            return 0

        written = 0
        for folder in folders:
            folder_id = str(folder["id"])
            # The home folder has the workspace's id: its projects belong to the workspace group itself.
            if folder_id != workspace_id:
                await self._write_group(folder_id, folder.get("name"), parent_id=workspace_id)
            try:
                projects = await self._read_items(
                    data_source.list_folder_projects(folder_id), f"Listing the projects of folder {folder_id}"
                )
            except (TaskadeSourceError, httpx.TransportError) as e:
                await self._skip(f"folder {folder_id}", e)
                continue
            batch: list[tuple[Record, list[Permission]]] = []
            for project in projects:
                project_id = str(project["id"])
                if project_id in seen_projects:
                    continue
                seen_projects.add(project_id)
                try:
                    batch.append((await self._project_record(data_source, project, folder_id), []))
                except (TaskadeSourceError, httpx.TransportError) as e:
                    await self._skip(f"project {project_id}", e)
                    continue
                if len(batch) >= _BATCH_SIZE:
                    await self._write_records(batch)
                    written += len(batch)
                    batch = []
            if batch:
                await self._write_records(batch)
                written += len(batch)
        return written

    async def _write_records(self, batch: "list[tuple[Record, list[Permission]]]") -> None:
        """Write the records, and index again a project whose index holds an edit that was since undone.

        Indexing that read a project live can have read an edit made after the sync. When the edit is undone before
        the next sync, the revision is the stored one again, so the save alone would keep that edit in the index.
        """
        saved = await self.data_entities_processor.on_new_records(batch)
        # One still being indexed is looked at again on the next sync.
        settled = [
            record for record in saved
            if record.external_record_id in self._diverged
            and record.indexing_status != ProgressStatus.IN_PROGRESS.value
        ]
        undone = [record for record in settled if record.indexing_status == ProgressStatus.COMPLETED.value]
        if undone:
            await self.data_entities_processor.reindex_existing_records(undone)
        self._diverged.difference_update(record.external_record_id for record in settled)

    async def _write_group(self, external_id: str, name: Optional[str], parent_id: Optional[str]) -> None:
        now = get_epoch_timestamp_in_ms()
        group = RecordGroup(
            org_id=self.data_entities_processor.org_id,
            name=(name or "").strip() or external_id,
            external_group_id=external_id,
            parent_external_group_id=parent_id,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            group_type=RecordGroupType.PROJECT,
            inherit_permissions=True,
            created_at=now,
            updated_at=now,
        )
        await self.data_entities_processor.on_new_record_groups([(group, [])])

    async def _project_record(
        self, data_source: TaskadeDataSource, project: dict[str, Any], group_id: str
    ) -> FileRecord:
        project_id = str(project["id"])
        title = str(project.get("name") or "").strip() or f"Untitled project {project_id}"
        asked = self._reindexes.get(project_id, 0)
        markdown, body = await self._project_content(data_source, project_id, title)
        revision = content_revision(body)
        self._remember(project_id, revision, markdown, asked)
        record = FileRecord(
            id=new_record_id(self.connector_id, project_id),
            org_id=self.data_entities_processor.org_id,
            record_name=title,
            record_type=RecordType.FILE.value,
            external_record_id=project_id,
            external_revision_id=revision,
            external_record_group_id=group_id,
            record_group_type=RecordGroupType.PROJECT,
            origin=OriginTypes.CONNECTOR.value,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            version=0,
            # The API returns no creation or edit time, so the source timestamps are left unset.
            weburl=TASKADE_PROJECT_URL.format(project_id=project_id),
            mime_type=MimeTypes.MARKDOWN.value,
            extension="md",
            is_file=True,
            size_in_bytes=len(markdown.encode("utf-8")),
            inherit_permissions=True,
        )
        if self.indexing_filters.is_enabled(IndexingFilterKey.ENABLE_MANUAL_SYNC, default=False):
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        return record

    async def _project_content(self, data_source: TaskadeDataSource, project_id: str, title: str) -> tuple[str, str]:
        """The project's Markdown and its body, from every page of its tasks and, when enabled, their notes."""
        tasks: list[dict[str, Any]] = []
        after: Optional[str] = None
        while True:
            response = await data_source.list_project_tasks(project_id, after=after)
            if not response.success:
                raise TaskadeSourceError(f"Listing the tasks of project {project_id}", response)
            items = response.data.get("items")
            if not isinstance(items, list):
                raise TaskadeSourceError(
                    f"Listing the tasks of project {project_id}",
                    TaskadeResponse(success=False, status=response.status, message="the answer has no items"),
                )
            tasks.extend(_valid_items(items, f"Listing the tasks of project {project_id}", response.status))
            if not response.data.get("hasMore"):
                break
            next_cursor = response.data.get("nextCursor")
            if not next_cursor or next_cursor == after:
                raise TaskadeSourceError(
                    f"Listing the tasks of project {project_id}",
                    TaskadeResponse(success=False, status=response.status, message="the next page has no new cursor"),
                )
            after = str(next_cursor)

        notes: dict[str, str] = {}
        if self.include_task_notes:
            for task in tasks:
                task_id = str(task["id"])
                response = await data_source.get_task_note(project_id, task_id)
                if response.status == HttpStatusCode.NOT_FOUND.value:
                    continue  # Taskade answers 404 for a task without a note
                if not response.success:
                    raise TaskadeSourceError(f"Reading the note of task {task_id} in project {project_id}", response)
                item = response.data.get("item")
                value = str(item.get("value") or "").strip() if isinstance(item, dict) else ""
                if value:
                    notes[task_id] = value
        return project_markdown(title, tasks, notes)

    async def _read_items(self, call: Awaitable[TaskadeResponse], operation: str) -> list[dict[str, Any]]:
        """The ``items`` of a listing. A failed or malformed answer raises: it is never read as "none"."""
        response = await call
        if response.status == HttpStatusCode.UNAUTHORIZED.value:
            await self._notify_auth_failure(response)
            raise ConnectorInitError(
                f"Taskade rejected the personal access token ({_brief(response)}). "
                "Create a new token in Taskade under Settings > API."
            )
        if not response.success:
            raise TaskadeSourceError(operation, response)
        items = response.data.get("items")
        if not isinstance(items, list):
            raise TaskadeSourceError(
                operation, TaskadeResponse(success=False, status=response.status, message="the answer has no items")
            )
        return _valid_items(items, operation, response.status)

    async def _skip(self, what: str, error: Exception) -> None:
        """A container or project that could not be read keeps what is stored: the full sync unlinks nothing.
        A rejected token stops the run instead: a static token has no refresh."""
        if isinstance(error, TaskadeSourceError) and error.status_code == HttpStatusCode.UNAUTHORIZED.value:
            await self._notify_auth_failure(error.response)
            raise ConnectorInitError(
                f"Taskade rejected the personal access token ({_brief(error.response)}). "
                "Create a new token in Taskade under Settings > API."
            ) from error
        self._complete = False
        self._skipped.append(what)
        reason = error if isinstance(error, TaskadeSourceError) else f"{type(error).__name__} after retries"
        self.logger.warning("Skipping Taskade %s: %s", what, reason)

    def _remember(self, project_id: str, revision: Optional[str], markdown: str, asked: int) -> None:
        """Keep the Markdown for indexing, unless a reindex was asked for since ``asked`` was read: it wants a
        read that began after it."""
        if asked != self._reindexes.get(project_id, 0):
            return
        self._forget(project_id)
        size = len(markdown.encode("utf-8"))
        if size > _CACHE_MAX_BYTES:
            return
        self._content_cache[project_id] = (revision, markdown)
        self._cache_bytes += size
        while self._cache_bytes > _CACHE_TOTAL_BYTES:
            _, (_, oldest) = self._content_cache.popitem(last=False)
            self._cache_bytes -= len(oldest.encode("utf-8"))

    def _forget(self, project_id: str) -> None:
        kept = self._content_cache.pop(project_id, None)
        if kept is not None:
            self._cache_bytes -= len(kept[1].encode("utf-8"))

    async def _notify_skipped(self) -> None:
        named = ", ".join(self._skipped[:_MAX_NAMED])
        more = len(self._skipped) - _MAX_NAMED
        message = (
            f"{self.display_name}: {len(self._skipped)} Taskade containers or projects could not be read and were "
            f"skipped: {named}" + (f", and {more} more" if more > 0 else "") + ". What was synced from them is kept."
        )
        try:
            await self.notify(
                type=NotificationType.CONNECTOR_RECORD_GROUP_SYNC_ERROR,
                severity=NotificationSeverity.WARNING,
                title=f"{self.display_name}: some Taskade items were skipped",
                message=message,
            )
        except Exception as e:
            self.logger.warning("Could not send the skipped-items notification: %s", e)

    async def _notify_auth_failure(self, response: TaskadeResponse) -> None:
        try:
            await self.notify(
                type=NotificationType.CONNECTOR_AUTH_ERROR,
                severity=NotificationSeverity.ERROR,
                title=f"{self.display_name}: Taskade rejected the token",
                message=f"{self.display_name}: Taskade rejected the personal access token ({_brief(response)}). "
                        "Create a new token in Taskade under Settings > API and save it in the connector.",
            )
        except Exception as e:
            self.logger.warning("Could not send the authentication notification: %s", e)

    # ------------------------------------------------------------------ content

    async def stream_record(self, record: Record, user_id: Optional[str] = None,
                            convertTo: Optional[str] = None) -> StreamingResponse:
        project_id = record.external_record_id
        lock = self._stream_locks.setdefault(project_id, asyncio.Lock())
        async with lock:
            if self.data_source is None:
                raise connector_not_ready(self.display_name)
            cached = self._content_cache.get(project_id)
            if cached is not None and cached[0] == record.external_revision_id:
                return self._markdown_response(record, cached[1])
            return self._markdown_response(record, await self._read_live(self.data_source, record))

    async def _read_live(self, data_source: TaskadeDataSource, record: Record) -> str:
        """The project's Markdown as it is now, kept for the record's revision: a paced read of many task notes can
        outlast the download that asked for it, and the retry then streams what this read built."""
        project_id = record.external_record_id
        asked = self._reindexes.get(project_id, 0)
        try:
            # An instance that has not synced since it started reads the saved settings first.
            await self._load_settings()
            markdown, body = await self._project_content(data_source, project_id, record.record_name)
        except httpx.TransportError as e:
            self.logger.warning("Streaming Taskade project %s failed: %s after retries", project_id, type(e).__name__)
            raise to_stream_error(e, connector=self.display_name) from e
        except TaskadeSourceError as e:
            self.logger.warning("Streaming Taskade project %s failed: %s", project_id, e)
            if e.status_code == HttpStatusCode.NOT_FOUND.value:
                raise not_found_at_source(self.display_name) from e
            raise map_source_status(
                e.status_code, connector=self.display_name, retry_after=e.response.retry_after
            ) from e
        if content_revision(body) != record.external_revision_id:
            self._diverged.add(project_id)
        self._remember(project_id, record.external_revision_id, markdown, asked)
        return markdown

    @staticmethod
    def _markdown_response(record: Record, markdown: str) -> StreamingResponse:
        return create_stream_record_response(
            BytesIO(markdown.encode("utf-8")),
            filename=f"{record.record_name}.md",
            mime_type=MimeTypes.MARKDOWN.value,
            fallback_filename=f"record_{record.id}.md",
        )

    async def get_signed_url(self, record: Record) -> Optional[str]:
        """No signed URL: the content is built from the task list at stream time."""
        return None

    async def reindex_records(self, record_results: list[Record]) -> None:
        """Re-queue the records; indexing streams each one again, so it reads the project as it is now."""
        for record in record_results:
            project_id = record.external_record_id
            self._reindexes[project_id] = self._reindexes.get(project_id, 0) + 1
            self._forget(project_id)
        if record_results:
            await self.data_entities_processor.reindex_existing_records(record_results)

    # ------------------------------------------------------------------ filters and the rest

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> FilterOptionsResponse:
        if filter_key != SyncFilterKey.SPACE_IDS.value:
            raise ValueError(f"Unsupported filter: {filter_key}")
        data_source = self.data_source or await self._build_data_source()
        response = await data_source.list_workspaces()
        if not response.success:
            self.logger.warning("Listing Taskade workspaces for the filter failed: %s", response.describe())
            return FilterOptionsResponse(
                success=False, options=[], page=page, limit=limit, has_more=False,
                message=f"Taskade could not list workspaces ({_brief(response)}).",
            )
        options = [
            FilterOption(id=str(item["id"]), label=str(item.get("name") or item["id"]))
            for item in response.data.get("items") or []
            if isinstance(item, dict) and item.get("id")
        ]
        if search:
            options = [option for option in options if search.lower() in option.label.lower()]
        start = max(page - 1, 0) * limit
        return FilterOptionsResponse(
            success=True,
            options=options[start:start + limit],
            page=page,
            limit=limit,
            has_more=start + limit < len(options),
        )

    async def handle_webhook_notification(self, notification: dict) -> None:
        """Not used: the connector syncs on a schedule."""
        self.logger.debug("Ignoring a webhook notification: the Taskade connector syncs on a schedule")

    async def cleanup(self) -> None:
        clients = [*self._retired_clients, *([self.client] if self.client is not None else [])]
        self._retired_clients, self.client, self.data_source, self._token = [], None, None, None
        self._content_cache.clear()
        self._cache_bytes = 0
        self._reindexes.clear()
        self._diverged.clear()
        for client in clients:
            try:
                await client.get_client().close()
            except Exception as e:
                self.logger.warning("Closing a Taskade client failed: %s", e)


def _valid_items(items: list[Any], operation: str, status: int) -> list[dict[str, Any]]:
    """The entries of a listing. The spec allows a null entry, which is skipped; any other entry without an id
    fails the whole listing, so a partial answer never replaces what is stored."""
    valid = []
    for item in items:
        if item is None:
            continue
        if not isinstance(item, dict) or not item.get("id"):
            raise TaskadeSourceError(
                operation, TaskadeResponse(success=False, status=status, message="the answer has an entry with no id")
            )
        valid.append(item)
    return valid
