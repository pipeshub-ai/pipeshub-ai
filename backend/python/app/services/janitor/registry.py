"""The janitor's task list and the loop the connectors service starts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.sources.custom_source.cleanup import CustomSourceCleanupTask
from app.connectors.sources.custom_source.watch_task import CustomSourceWatchTask
from app.connectors.sources.localKB.push.orphan_sweep import PushOrphanSweep
from app.core.org_context import spawn_detached
from app.services.janitor.connector_cache import ConnectorCacheOrphansTask
from app.services.janitor.heartbeat import HeartbeatTask
from app.services.janitor.kb_abandoned_uploads import KbAbandonedUploads
from app.services.janitor.org_redis_keys import OrgRedisKeysTask
from app.services.janitor.runner import JanitorRunner, janitor_disabled
from app.services.janitor.settings import TASK_NAME
from app.services.janitor.stream_groups import StreamGroupsTask
from app.services.janitor.tasks.agent_purge import AgentPurgeTask
from app.services.janitor.tasks.artifact_orphans import ArtifactOrphansTask
from app.services.janitor.tasks.conversation_record_redaction import (
    ConversationRecordRedactionTask,
)
from app.services.janitor.tasks.crm_orphans import CrmOrphansTask
from app.services.janitor.tasks.dangling_graph_edges import DanglingGraphEdgesTask
from app.services.janitor.tasks.dashboard_reports import DashboardReportsTask
from app.services.janitor.tasks.orphan_code_blocks import OrphanCodeBlocksTask
from app.services.janitor.tasks.orphan_graph_nodes import OrphanGraphNodesTask
from app.services.janitor.tasks.orphan_vector_points import OrphanVectorPoints
from app.services.janitor.tasks.project_purge import ProjectPurgeTask
from app.services.janitor.tasks.skill_orphans import SkillOrphansTask
from app.services.janitor.tasks.toolset_credential_orphans import (
    ToolsetCredentialOrphansTask,
)
from app.services.janitor.tasks.ungranted_per_user_records import (
    UngrantedPerUserRecords,
)
from app.services.janitor.temp_dirs import TempDirsTask

if TYPE_CHECKING:
    import asyncio

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorTask


def default_tasks(app_container: Any, graph_provider: IGraphDBProvider | None) -> list[JanitorTask]:  # noqa: ANN401
    """The shared tasks, in the order each tick runs them."""
    from app.connectors.sources.custom_source.removal import SourceRemovalTask
    from app.services.chat_attachments.abandoned import ChatAbandonedUploadsTask
    from app.services.chat_attachments.cancelled import ChatCancelledUploadsTask

    return [
        HeartbeatTask(),
        CustomSourceWatchTask(),
        PushOrphanSweep(),
        ChatAbandonedUploadsTask(),
        ChatCancelledUploadsTask(),
        AgentPurgeTask(),
        ProjectPurgeTask(),
        SkillOrphansTask(),
        ToolsetCredentialOrphansTask(),
        ArtifactOrphansTask(),
        ConversationRecordRedactionTask(),
        DashboardReportsTask(),
        TempDirsTask(),
        ConnectorCacheOrphansTask(),
        KbAbandonedUploads(),
        CustomSourceCleanupTask(),
        StreamGroupsTask(),
        OrgRedisKeysTask(),
        SourceRemovalTask(),
        CrmOrphansTask(),
        OrphanGraphNodesTask(),
        UngrantedPerUserRecords(),
        OrphanVectorPoints(),
        DanglingGraphEdgesTask(),
        OrphanCodeBlocksTask(),
    ]


def _assert_unique_names(tasks: list[JanitorTask]) -> None:
    seen: set[str] = set()
    for task in tasks:
        if not TASK_NAME.match(task.name):
            raise ValueError(f"janitor task name {task.name!r} is not camelCase (^[a-z][A-Za-z0-9]{{1,63}}$)")
        if task.name in seen:
            raise ValueError(f"two janitor tasks are named {task.name!r}")
        seen.add(task.name)


async def build_tasks(app_container: Any, graph_provider: IGraphDBProvider | None) -> list[JanitorTask]:  # noqa: ANN401
    from app.edition_services import janitor_extra_tasks

    tasks = default_tasks(app_container, graph_provider)
    tasks += await janitor_extra_tasks(app_container, graph_provider)
    _assert_unique_names(tasks)
    return tasks


async def run_janitor_loop(app_container: Any, graph_provider: IGraphDBProvider | None) -> None:  # noqa: ANN401
    """What the connectors service spawns; runs until cancelled."""
    from app.edition_services import janitor_settings_config
    from app.services.messaging.utils import MessagingUtils

    tasks = await build_tasks(app_container, graph_provider)
    runner = JanitorRunner(
        app_container=app_container,
        graph_provider=graph_provider,
        tasks=tasks,
        settings_config=lambda: janitor_settings_config(app_container),
        raw_config=app_container.config_service(),
        redis_config=lambda: MessagingUtils._get_redis_config(app_container),
        logger=app_container.logger(),
    )
    await runner.run_forever()


def start_janitor(app_container: Any, graph_provider: IGraphDBProvider | None) -> asyncio.Task | None:  # noqa: ANN401
    """Spawn the loop unless ``JANITOR_DISABLED=true``."""
    if janitor_disabled():
        app_container.logger().info("Janitor not started: JANITOR_DISABLED=true")
        return None
    return spawn_detached(run_janitor_loop(app_container, graph_provider), name="janitor")
