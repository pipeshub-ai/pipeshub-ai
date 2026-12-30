"""The purge of a deleted user once their grace window has passed (``userPurged``), graph last.

Node asks (``userPurged``), this service does the graph, blob and key-value work and stores its answer
(``purge_results``); Node retries from that answer, so the event itself is never redelivered for a failed step.
Every step selects what still belongs to the user, so a second run resumes where the first stopped.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.agents.agent_credentials import revoke_agent_credentials
from app.agents.agent_loop.skills.graph_store import (
    erase_skill_author,
    transfer_skill_author,
)
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.base.user_access import delete_user_everywhere, prune_removals
from app.connectors.services.connector_delete_request import request_connector_delete
from app.connectors.sources.custom_source.doors import doors_for, has_source
from app.connectors.sources.local_repo import store as local_repo_store
from app.core.org_context import org_of
from app.models.entities import RecordType
from app.services.artifact_registry.erasure import ArtifactEraser
from app.services.chat_attachments.uploads import (
    UPLOADER_USER_FIELD,
    recorded_uploader,
)
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.principal_lifecycle.purge_results import write_user
from app.services.principal_lifecycle.user_connectors import (
    org_connector_ids,
    personal_connectors_of,
)
from app.services.principal_lifecycle.user_handover import (
    collections_to_follow,
    follow_projects,
    forget_handover,
)
from app.services.principal_lifecycle.user_transfer import (
    shared_keys,
    transfer_user_ownership,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable

PURGE_ACTOR = "system:userPurge"
# Pages of owned artifacts one run erases before it answers busy.
ARTIFACT_ROUNDS = 20
# Records whose uploader is forgotten per write.
UPLOADER_BATCH = 1000


@dataclass
class PurgeDeps:
    graph: Any  # IGraphDBProvider
    config_service: Any  # ConfigurationService
    producer: Any  # the messaging producer
    blobs: Any  # BlobPurger
    # The user's MCP, toolset and API toolset keys (the deletion handler's own steps, run again).
    erase_user_kv: Callable[[], Awaitable[None]]
    logger: logging.Logger
    # Deletes one knowledge base, no access check (``KnowledgeBaseService.delete_unchecked``); for ``delete_data``.
    delete_kb: Callable[[str], Awaitable[dict[str, Any]]] | None = None


def _answer(state: str, counts: dict[str, int], **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"state": state, "counts": counts, **extra}


async def forget_uploader(graph: Any, org_id: str, uploader_ids: list[str | None]) -> int:  # noqa: ANN401
    """The org's records stop naming the person as their uploader; the records stay, as their knowledge bases do.
    Each write holds only while the record still names them, so a second run finds nothing. Returns how many changed."""
    changed = 0
    for uploader in {u for u in uploader_ids if u}:
        rows = await graph.get_nodes_by_filters(
            CollectionNames.RECORDS.value, {"orgId": org_id, "uploadedBy": uploader}, raise_on_error=True,
        )
        keys = [str(k) for k in (r.get("id") or r.get("_key") for r in rows) if k]
        for i in range(0, len(keys), UPLOADER_BATCH):
            changed += len(await graph.update_nodes_fields_if_match(
                CollectionNames.RECORDS.value,
                [(key, {"uploadedBy": None}, {"uploadedBy": uploader}) for key in keys[i:i + UPLOADER_BATCH]],
            ))
    return changed


async def keep_uploader_of_chat_files(graph: Any, org_id: str, user_id: str, user_key: str) -> int:  # noqa: ANN401
    """The person's chat attachments and files made in chats that are still there name them by user id, where none is
    named yet. Their chats may have passed to an admin, and whose a file was decides which chats open it to the others in them; the OWNER edge that
    says so goes with the graph user. Returns how many were written."""
    records = CollectionNames.RECORDS.value
    edges = await graph.get_edges_from_node(
        f"{CollectionNames.USERS.value}/{user_key}", CollectionNames.PERMISSION.value, raise_on_error=True,
    )
    targets = [str(e.get("_to") or "").partition("/") for e in edges or [] if e.get("role") == "OWNER"]
    owned = sorted({key for collection, _, key in targets if collection == records and key})
    written = 0
    for i in range(0, len(owned), UPLOADER_BATCH):
        rows = await graph.get_nodes_by_field_in(records, "id", owned[i:i + UPLOADER_BATCH], raise_on_error=True)
        written += len(await graph.update_nodes_fields_if_match(records, [
            (key, {UPLOADER_USER_FIELD: user_id}, {UPLOADER_USER_FIELD: None}) for row in rows
            if (key := _doc_key(row)) and org_of(row) == org_id and recorded_uploader(row) is None
            and (row.get("connectorName") == Connectors.ATTACHMENTS.value or row.get("recordType") == RecordType.ARTIFACT.value)
        ]))
    return written


async def private_items(
    graph: Any, org_id: str, user_id: str, user_key: str | None,  # noqa: ANN401
) -> dict[str, tuple[str, list[dict[str, Any]]]]:
    """The live knowledge bases, agents and templates the user still created that nobody else reaches, by kind:
    ``{name: (collection, docs)}``. Shared ones are left for the heir (``transfer_user_ownership``)."""
    kinds: dict[str, tuple[str, dict[str, Any]]] = {
        "kbs": (CollectionNames.APPS.value, {"orgId": org_id, "type": Connectors.KNOWLEDGE_BASE.value, "createdBy": user_id}),
    }
    if user_key:
        kinds["agents"] = (CollectionNames.AGENT_INSTANCES.value, {"createdBy": user_key})
        kinds["templates"] = (CollectionNames.AGENT_TEMPLATES.value, {"createdBy": user_key})
    out: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    for name, (collection, filters) in kinds.items():
        docs = [
            d for d in await graph.get_nodes_by_filters(collection, filters, raise_on_error=True)
            if not d.get("isDeleted")
        ]
        shared = await shared_keys(graph, collection, docs, user_key)
        out[name] = (collection, [d for d in docs if _doc_key(d) and _doc_key(d) not in shared])
    return out


def _doc_key(doc: dict[str, Any]) -> str | None:
    key = doc.get("id") or doc.get("_key")
    return str(key) if key else None


async def delete_private_items(deps: PurgeDeps, org_id: str, user_id: str, user_key: str | None) -> dict[str, int]:
    """Deletes what ``private_items`` finds. Knowledge bases go through their own delete (records, vectors and files
    with them); agents and templates are soft-deleted, so their own purges take them after the grace window, and a
    service agent's sign-ins go now, as the delete route does. Each step can run again. Returns counts."""
    if deps.delete_kb is None:
        raise RuntimeError("delete_data needs delete_kb")
    graph = deps.graph
    counts: dict[str, int] = {}
    now = get_epoch_timestamp_in_ms()
    for name, (collection, docs) in (await private_items(graph, org_id, user_id, user_key)).items():
        counts[f"{name}Deleted"] = 0
        for doc in docs:
            key = _doc_key(doc)
            if collection == CollectionNames.APPS.value:
                result = await deps.delete_kb(key)
                if not result.get("success"):
                    raise RuntimeError(f"knowledge base {key} not deleted: {result.get('reason')}")
            else:
                await graph.update_node(key, collection, {
                    "isDeleted": True, "deletedAtTimestamp": now, "deletedByUserId": PURGE_ACTOR,
                })
                if doc.get("isServiceAccount"):
                    await revoke_agent_credentials(deps.config_service, org_id, key, deps.logger)
            counts[f"{name}Deleted"] += 1
    return counts


async def purge_user(
    deps: PurgeDeps,
    org_id: str,
    user_id: str,
    user_key: str | None,
    heir_user_id: str | None,
    *,
    dry_run: bool,
    connector_deletes: list[str] | None = None,
    delete_data: bool = False,
    requested_at: int | None = None,
    project_owners: dict[str, str] | None = None,
    passed_on_chats: list[str] | None = None,
) -> dict[str, Any]:
    """Purges one deleted user and stores the answer: done, busy (connector deletes still running), refused (the
    user is active again), failed (with the step) or dryRun (counts only). ``connector_deletes`` are the connectors an
    earlier answer listed as deleting (``deleting``), which Node hands back. With ``delete_data`` (the admin's choice at
    the delete) only what someone else reaches passes to the heir; the rest is deleted. ``requested_at`` names the
    request; ``passed_on_chats`` are the user's chats that are someone else's now, whose made files stay (None: not known,
    so files made in any chat stay); ``project_owners``: as in ``transfer_user_ownership``; the
    answer carries the request back, since every request of the user is answered at the same key. Raises only when the answer
    cannot be stored."""
    counts: dict[str, int] = {}
    step = ["resolve"]
    try:
        result = await _purge(
            deps, org_id, user_id, user_key, heir_user_id, dry_run=dry_run, counts=counts, step=step,
            connector_deletes=set(connector_deletes or ()), delete_data=delete_data, project_owners=project_owners,
            passed_on_chats=None if passed_on_chats is None else frozenset(passed_on_chats),
        )
    except Exception:
        deps.logger.error("user purge failed at step %s", step[0], exc_info=True)
        result = _answer("failed", counts, error=step[0])
    if requested_at is not None:
        result = {**result, "requestedAt": requested_at}
    if not await write_user(deps.config_service, org_id, user_id, result):
        deps.logger.info("user purge answer superseded by a later request; not stored")
        return result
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
    connector_deletes: set[str],
    delete_data: bool = False,
    project_owners: dict[str, str] | None = None,
    passed_on_chats: frozenset[str] | None = None,
) -> dict[str, Any]:
    graph = deps.graph
    user = await graph.get_document(user_key, CollectionNames.USERS.value, raise_on_error=True) if user_key else None
    if user is not None and user.get("isActive") is True:
        return _answer("refused", counts)
    # Without a graph user (never made, or removed by an earlier pass) only the graph user's own steps are skipped: the
    # personal connectors, local files and keys are found by the user id.
    has_node = bool(user_key) and user is not None

    connectors = await personal_connectors_of(graph, org_id, user_id)
    counts["personalConnectors"] = len(connectors)
    if dry_run:
        if heir_user_id:
            planned = await transfer_user_ownership(
                graph, org_id, user_key=user_key, user_id=user_id, heir_user_id=heir_user_id, dry_run=True,
                only_shared=delete_data, project_owners=project_owners,
            )
            # What follows its project comes back to the user first, and then goes to the project's owner.
            follows = [
                item for item, *_ in await collections_to_follow(graph, deps.config_service, org_id, user_id, project_owners or {})
                if (project_owners or {}).get(str(item["id"])) != user_id
            ] if has_node else []
            counts.update(kbs=planned.kbs + len(follows), agents=planned.agents, templates=planned.templates, teams=planned.teams)
        if delete_data:
            private = await private_items(graph, org_id, user_id, user_key)
            counts.update({f"{name}Deleted": len(docs) for name, (_, docs) in private.items()})
        return _answer("dryRun", counts)

    # Again, for a delete whose transfer failed or found no heir then. Without the graph user, what is keyed by the
    # user id (knowledge bases, skills stamped at run time) and by a known stale key still moves.
    step[0] = "transfer"
    if heir_user_id:
        if has_node:
            await follow_projects(graph, deps.config_service, org_id, user_id, user_key, project_owners or {})
        moved = await transfer_user_ownership(
            graph, org_id, user_key=user_key, user_id=user_id, heir_user_id=heir_user_id, only_shared=delete_data,
            project_owners=project_owners,
        )
        counts.update(kbs=moved.kbs, agents=moved.agents, templates=moved.templates, teams=moved.teams)
    if heir_user_id and not delete_data:
        counts["skills"], _ = await transfer_skill_author(graph, org_id, [user_key, user_id], moved.heir_key)
    else:
        # Personal skills are erased; team and org ones pass to the org.
        counts["skillsErased"], _ = await erase_skill_author(graph, org_id, [user_key, user_id])

    if delete_data:
        step[0] = "privateData"
        counts.update(await delete_private_items(deps, org_id, user_id, user_key))

    step[0] = "uploader"
    counts["uploaderCleared"] = await forget_uploader(graph, org_id, [user_id, user_key])

    # The connector delete takes the records, vectors, files and schedules; the owner is gone, so agents that use
    # one lose it, as after an admin's forced delete.
    step[0] = "personalConnectors"
    deleting: list[str] = []
    failed: list[str] = []
    for app in connectors:
        key = str(app.get("id") or app.get("_key"))
        deleting.append(key)
        if app.get("status") != APP_STATUS_DELETING:
            # Asked for before and no longer deleting, yet still there: that delete failed and put the status back.
            if key in connector_deletes:
                failed.append(key)
            await request_connector_delete(
                graph, deps.producer, org_id, key, app, config_service=deps.config_service, actor=PURGE_ACTOR, logger=deps.logger,
            )
    if failed:
        deps.logger.error("user purge: the delete of connector(s) %s failed; asked again", ", ".join(failed))
        counts["connectorDeletesFailed"] = len(failed)
        return _answer("failed", counts, error=step[0], deleting=deleting)
    if connectors:
        return _answer("busy", counts, deleting=deleting)

    step[0] = "localRepo"
    counts["localRepoDir"] = int(await asyncio.to_thread(local_repo_store.remove_user_dir, org_id, user_id))

    if user_key:
        step[0] = "artifacts"
        eraser = ArtifactEraser(graph, deps.blobs)
        counts["artifacts"] = 0
        for _ in range(ARTIFACT_ROUNDS):
            report = await eraser.erase_owned_by(
                org_id, user_key, stays=lambda chat: passed_on_chats is None or chat in passed_on_chats,
            )
            counts["artifacts"] += report.artifacts
            if not report.remaining:
                break
        else:
            return _answer("busy", counts)

    step[0] = "keyValue"
    connector_ids = await org_connector_ids(graph, org_id)
    # Records only this user's per-user connection could read are not removed here yet.
    counts["perUserConnections"] = await delete_user_everywhere(deps.config_service, connector_ids, user_id)
    # The removal markers guard the removed connection against a stale write; the account itself goes now.
    counts["removalMarkers"] = sum([
        await prune_removals(deps.config_service, connector_id, user_id, keep=0) for connector_id in connector_ids
    ])
    await deps.erase_user_kv()
    await forget_handover(deps.config_service, org_id, user_id)

    if not has_node:
        return _answer("done", counts)
    step[0] = "chatFileUploader"
    counts["chatFilesNamed"] = await keep_uploader_of_chat_files(graph, org_id, user_id, user_key)
    step[0] = "graph"
    store = GraphDataStore(deps.logger, graph)
    if await has_source(store, org_id):
        await doors_for(store, deps.config_service).remove(org_id, user_key)
    else:
        await graph.delete_nodes_and_edges([user_key], CollectionNames.USERS.value)
    counts["graphUser"] = 1
    return _answer("done", counts)
