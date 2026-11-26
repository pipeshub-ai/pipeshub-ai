"""The purge of a deleted user once their grace window has passed (``userPurged``), graph last.

Node asks (``userPurged``), this service does the graph, blob and key-value work and stores its answer
(``purge_results``); Node retries from that answer, so the event itself is never redelivered for a failed step.
Every step selects what still belongs to the user, so a second run resumes where the first stopped.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.agents.agent_loop.skills.graph_store import (
    erase_skill_author,
    transfer_skill_author,
)
from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.user_access import delete_user_everywhere
from app.connectors.services.connector_delete_request import request_connector_delete
from app.connectors.sources.local_repo import store as local_repo_store
from app.services.artifact_registry.erasure import ArtifactEraser
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.principal_lifecycle.purge_results import write_user
from app.services.principal_lifecycle.user_connectors import (
    org_connector_ids,
    personal_connectors_of,
)
from app.services.principal_lifecycle.user_transfer import transfer_user_ownership

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable

PURGE_ACTOR = "system:userPurge"
# Pages of owned artifacts one run erases before it answers busy.
ARTIFACT_ROUNDS = 20


@dataclass
class PurgeDeps:
    graph: Any  # IGraphDBProvider
    config_service: Any  # ConfigurationService
    producer: Any  # the messaging producer
    blobs: Any  # BlobPurger
    # The user's MCP, toolset and API toolset keys (the deletion handler's own steps, run again).
    erase_user_kv: Callable[[], Awaitable[None]]
    logger: logging.Logger


def _answer(state: str, counts: dict[str, int], **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"state": state, "counts": counts, **extra}


async def purge_user(
    deps: PurgeDeps,
    org_id: str,
    user_id: str,
    user_key: str | None,
    heir_user_id: str | None,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    """Purges one deleted user and stores the answer: done, busy (connector deletes still running), refused (the
    user is active again), failed (with the step) or dryRun (counts only). Raises only when the answer cannot be
    stored."""
    counts: dict[str, int] = {}
    step = ["resolve"]
    try:
        result = await _purge(deps, org_id, user_id, user_key, heir_user_id, dry_run=dry_run, counts=counts, step=step)
    except Exception:
        deps.logger.error("user purge failed at step %s", step[0], exc_info=True)
        result = _answer("failed", counts, error=step[0])
    await write_user(deps.config_service, org_id, user_id, result)
    deps.logger.info("user purge answered %s with %s", result["state"], counts)
    return result


async def _purge(
    deps: PurgeDeps,
    org_id: str,
    user_id: str,
    user_key: str | None,
    heir_user_id: str | None,
    *,
    dry_run: bool,
    counts: dict[str, int],
    step: list[str],
) -> dict[str, Any]:
    graph = deps.graph
    user = await graph.get_document(user_key, CollectionNames.USERS.value, raise_on_error=True) if user_key else None
    if not user_key or user is None:
        return _answer("done", counts)
    if user.get("isActive") is True:
        return _answer("refused", counts)

    connectors = await personal_connectors_of(graph, org_id, user_id)
    counts["personalConnectors"] = len(connectors)
    if dry_run:
        if heir_user_id:
            planned = await transfer_user_ownership(
                graph, org_id, user_key=user_key, user_id=user_id, heir_user_id=heir_user_id, dry_run=True,
            )
            counts.update(kbs=planned.kbs, agents=planned.agents, templates=planned.templates)
        return _answer("dryRun", counts)

    # Again, for a delete whose transfer failed or found no heir then.
    step[0] = "transfer"
    if heir_user_id:
        moved = await transfer_user_ownership(graph, org_id, user_key=user_key, user_id=user_id, heir_user_id=heir_user_id)
        counts.update(kbs=moved.kbs, agents=moved.agents, templates=moved.templates)
        counts["skills"], _ = await transfer_skill_author(graph, org_id, [user_key, user_id], moved.heir_key)
    else:
        counts["skillsErased"], _ = await erase_skill_author(graph, org_id, [user_key, user_id])

    # The connector delete takes the records, vectors, files and schedules; the owner is gone, so agents that use
    # one lose it, as after an admin's forced delete.
    step[0] = "personalConnectors"
    for app in connectors:
        if app.get("status") != APP_STATUS_DELETING:
            key = str(app.get("id") or app.get("_key"))
            await request_connector_delete(graph, deps.producer, org_id, key, app, actor=PURGE_ACTOR, logger=deps.logger)
    if connectors:
        return _answer("busy", counts)

    step[0] = "localRepo"
    counts["localRepoDir"] = int(await asyncio.to_thread(local_repo_store.remove_user_dir, org_id, user_id))

    step[0] = "artifacts"
    eraser = ArtifactEraser(graph, deps.blobs)
    counts["artifacts"] = 0
    for _ in range(ARTIFACT_ROUNDS):
        report = await eraser.erase_owned_by(org_id, user_key)
        counts["artifacts"] += report.artifacts
        if not report.remaining:
            break
    else:
        return _answer("busy", counts)

    step[0] = "keyValue"
    # Records only this user's per-user connection could read are not removed here yet.
    counts["conn09Skipped"] = await delete_user_everywhere(
        deps.config_service, await org_connector_ids(graph, org_id), user_id,
    )
    await deps.erase_user_kv()

    step[0] = "graph"
    await graph.delete_nodes_and_edges([user_key], CollectionNames.USERS.value)
    counts["graphUser"] = 1
    return _answer("done", counts)
