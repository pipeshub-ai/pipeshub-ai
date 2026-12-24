"""Fetch full Slack thread tool for the chatbot agent.

Given a single Slack record id from the conversation context (a thread-burst
record, a thread-parent channel message, etc.), this tool resolves the
SLACK_THREAD RecordGroup the record belongs to and returns every record that
BELONGS_TO that group (thread-burst MessageRecords + dependent FileRecords),
shaped exactly like records produced by the normal retrieval flow in
`chat_helpers.py` so downstream tools (`fetch_full_record`, etc.) can reuse
them via the shared `virtual_record_id_to_result` map.

A Slack record that is in no single thread -- a run of channel messages
indexed as one record, or a message nobody replied to -- reads as itself
followed by the threads its messages started, if any.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Dict, List, Optional, TypeGuard

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.config.constants.arangodb import FOLDER_MIME_TYPES, CollectionNames, Connectors
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.harness.knowledge.read_gate import RecordReadGate
from app.utils.error_class import error_text
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.config.configuration_service import ConfigurationService
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.utils.chat_helpers import AdmitIds

logger = create_logger("fetch_slack_thread")


_SLACK_CONNECTOR_TYPES = {
    Connectors.SLACK.value,
    Connectors.SLACK_WORKSPACE.value,
}

# A Slack message timestamp, which is also its id: "1790752524.777929".
_SLACK_TS = re.compile(r"^\d{10}\.\d{6}$")

# A channel record can bundle many messages, several of which may have started
# a thread. A thread read of it looks up at most this many of its messages,
# and reads at most this many of their threads.
MAX_MESSAGES_CHECKED = 100
MAX_THREADS_PER_RECORD = 10
_THREAD_LOOKUP_CONCURRENCY = 8
# The Slack connectors end a message's block with this line when it has
# replies, so those messages are looked up first.
_REPLY_COUNT_MARKER = "Reply Count:"


def _turn_admission(
    scope_state: dict[str, Any] | None, graph_provider: IGraphDBProvider | None, org_id: str,
) -> AdmitIds | None:
    """The turn's people and dates as a check over ids, for the links named beside a record; None without a turn."""
    if scope_state is None or graph_provider is None:
        return None
    from app.agents.actions.knowledge_graph.ops.scope import ids_by_turn_filters

    return lambda ids: ids_by_turn_filters(scope_state, graph_provider, org_id, ids)


def _is_slack_meta(meta: dict[str, Any]) -> bool:
    """True for a record a Slack connector wrote."""
    name = meta.get("connector_name")
    name = getattr(name, "value", name)
    return str(name or "").upper() in _SLACK_CONNECTOR_TYPES


def _is_slack_ts(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(_SLACK_TS.match(value))


def _is_thread_group_external_id(value: object) -> bool:
    """A Slack thread's record group is `thread_<channel>_<parent ts>`."""
    return isinstance(value, str) and value.startswith("thread_")


async def has_slack_connector_configured(
    graph_provider: "IGraphDBProvider",
    user_id: str,
    org_id: str,
) -> bool:
    """Return True if the user/org has any configured Slack connector instance."""
    try:
        instances = await graph_provider.get_user_connector_instances(
            collection=CollectionNames.APPS.value,
            user_id=user_id,
            org_id=org_id,
            team_scope=ConnectorScope.TEAM.value,
            personal_scope=ConnectorScope.PERSONAL.value,
        )
        return any(
            str(i.get("type", "")).upper() in _SLACK_CONNECTOR_TYPES and bool(i.get("isConfigured"))
            for i in (instances or [])
        )
    except Exception as e:
        logger.warning(f"Slack connector check failed: {error_text(e)}")
        return False


def connector_instances_have_slack(instances: list[dict] | None) -> bool:
    """Slack check over an already-fetched connector-instance list — see
    :func:`app.utils.execute_query.connector_instances_have_sql`."""
    return any(
        str(i.get("type", "")).upper() in _SLACK_CONNECTOR_TYPES and bool(i.get("isConfigured"))
        for i in (instances or [])
    )


def agent_knowledge_has_slack_connector(agent_knowledge: Optional[List[Dict[str, Any]]]) -> bool:
    """Return True if the agent's attached knowledge includes a Slack connector.

    The default agent is synthesized with every user connector attached, so this
    is naturally True whenever the org has a Slack connector. Custom agents only
    return True when the user explicitly attached a Slack connector as knowledge.
    """
    if not agent_knowledge:
        return False
    return any(
        isinstance(k, dict) and str(k.get("type", "")).upper() in _SLACK_CONNECTOR_TYPES
        for k in agent_knowledge
    )


async def resolve_user_key(
    graph_provider: "IGraphDBProvider",
    user_id: str | None,
    org_id: str,
) -> str | None:
    """Map the chat's external ``userId`` to the user's graph key in ``org_id`` (a person in two orgs has a node in
    each), or None."""
    if not user_id:
        return None
    try:
        user = await graph_provider.get_user_by_user_id(user_id=user_id, org_id=org_id)
    except Exception as e:
        logger.warning("Failed to resolve user key for %s: %s", user_id, error_text(e))
        return None
    if not user:
        return None
    return user.get("_key") or user.get("id")


async def user_can_access_node(
    graph_provider: "IGraphDBProvider",
    node_id: str,
    user_key: str,
    org_id: str,
) -> bool:
    """True only if the node is in ``org_id`` and ``user_key`` may access it."""
    try:
        node = await graph_provider.get_knowledge_hub_node_access(
            node_id=node_id,
            user_key=user_key,
            org_id=org_id,
            folder_mime_types=FOLDER_MIME_TYPES,
        )
    except Exception as e:
        logger.warning("Access check failed for node %s: %s", node_id, error_text(e))
        return False
    # A placeholder is listed for browsing but is not a record to open: it is refused like one the user cannot read.
    return node is not None and node.get("isPlaceholder") is not True


class FetchSlackThreadArgs(BaseModel):
    """Required tool args for fetching a full Slack thread."""

    record_id: str = Field(
        ...,
        description=(
            "The Record ID of any Slack record currently in your context — a "
            "thread reply (its metadata shows isReply=True), a channel message, "
            "or a run of channel messages whose text shows \"Reply Count: N\". "
            "Use the exact Record ID value shown in the context — do NOT invent or guess."
        ),
    )
    reason: str = Field(
        default="Fetching full Slack thread to see all replies in context",
        description="Brief explanation of why the full thread is needed.",
    )


def _model_to_dict(record: Any) -> Dict[str, Any]:
    """Serialize a Record / RecordGroup model (or pass-through dict) to a JSON-safe dict."""
    if record is None:
        return {}
    if isinstance(record, dict):
        return record
    if hasattr(record, "model_dump"):
        try:
            return record.model_dump(mode="json")
        except Exception:
            return record.model_dump()
    return dict(record)


def _record_key(record: object) -> str | None:
    meta = _model_to_dict(record)
    return meta.get("id") or meta.get("_key")


def _note_shown_records(records: list[dict[str, Any]]) -> None:
    """Every thread record returned is in the answer's label."""
    from app.modules.agents.privacy.ledger import note_shown

    note_shown(
        records=[rid for r in records if (rid := _record_key(r))],
        vrids=[str(r["virtual_record_id"]) for r in records if isinstance(r, dict) and r.get("virtual_record_id")],
    )


async def _fetch_record_by_id(
    record_id: str,
    graph_provider: Optional["IGraphDBProvider"],
    blob_store: Optional["BlobStorage"],
    org_id: Optional[str],
    virtual_record_id_to_result: Dict[str, Any],
    connection_sources: Mapping[str, Iterable[str]] | None,
) -> Optional[Dict[str, Any]]:
    """
    Fetch a record by its graph record id.

    1. Fetch the Record from graph_provider to get virtual_record_id and metadata
    2. Check if already in map (by vrid)
    3. If not, fetch from blob_store via chat_helpers.get_record
    4. Add to map for future lookups
    """
    if not graph_provider or not blob_store or not org_id:
        logger.debug(
            "Cannot fetch record %s: missing graph_provider=%s, blob_store=%s, org_id=%s",
            record_id, graph_provider is not None, blob_store is not None, org_id is not None
        )
        return None

    try:
        graph_record = await graph_provider.get_record_by_id(record_id)
        if not graph_record:
            logger.debug("Record %s not found in graph", record_id)
            return None

        meta = _model_to_dict(graph_record)

        vrid = meta.get("virtual_record_id")
        if not vrid:
            logger.debug("Record %s exists in graph but has no virtual_record_id", record_id)
            return None

        if vrid in virtual_record_id_to_result:
            return virtual_record_id_to_result.get(vrid)

        record_id_value = meta.get("id") or meta.get("_key") or record_id
        virtual_to_record_map: Dict[str, Dict[str, Any]] = {
            vrid: {
                "id": record_id_value,
                "_key": record_id_value,
                "recordName": meta.get("record_name"),
                "recordType": meta.get("record_type"),
                "version": meta.get("version"),
                "origin": meta.get("origin"),
                "connectorName": meta.get("connector_name"),
                "connectorId": meta.get("connector_id"),
                "webUrl": meta.get("weburl"),
                "previewRenderable": meta.get("preview_renderable", True),
                "hideWeburl": meta.get("hide_weburl", False),
                "mimeType": meta.get("mime_type"),
                "sourceCreatedAtTimestamp": meta.get("source_created_at"),
                "sourceLastModifiedTimestamp": meta.get("source_updated_at"),
            }
        }

        from app.utils.chat_helpers import attach_connector_instance_names, get_record

        await attach_connector_instance_names(graph_provider, virtual_to_record_map.values(), connection_sources)
        await get_record(
            vrid,
            virtual_record_id_to_result,
            blob_store,
            org_id,
            virtual_to_record_map=virtual_to_record_map,
            graph_provider=graph_provider,
        )

        record = virtual_record_id_to_result.get(vrid)
        if not record:
            logger.debug("Could not fetch record from blob for vrid %s", vrid)
            return None

        if not record.get("id"):
            record["id"] = record_id
        record["virtual_record_id"] = vrid
        virtual_record_id_to_result[vrid] = record

        logger.info(
            "Fetched record %s (vrid=%s, name=%s) from blob storage",
            record_id, vrid, record.get("record_name") or record.get("recordName") or ""
        )

        return record

    except Exception as e:
        logger.warning("Error fetching record %s: %s", record_id, error_text(e))
        return None


async def _resolve_thread_record_group(
    record_id: str,
    graph_provider: "IGraphDBProvider",
    *,
    raise_on_error: bool = False,
) -> Optional[Dict[str, Any]]:
    """Resolve a Slack record id to its SLACK_THREAD RecordGroup id + connector_id.

    Two cases the caller might hand us:

    1. The record is already inside a SLACK_THREAD RG (thread-burst / file inside
       a thread). Identified by `is_reply=True` (or legacy record_group_type
       SLACK_THREAD on non-message records). We read `record_group_id` off the record.
    2. The record is a channel-level thread parent with replies
       (`is_reply=False`, `has_replies=True`). We derive the thread external id
       `thread_<channel>_<ts>` and look up the RG.

    A file shared in a thread counts as case 1, and a reply that was also sent
    to the channel (its `thread_id` is not its own ts) as case 2.

    Anything else (channel burst, non-parent single, non-Slack record) returns None
    — there is no single thread to expand; see
    :func:`_resolve_slack_channel_record` for the Slack records among them.

    A graph read that fails also returns None, unless ``raise_on_error`` is
    set: a caller that answers "not a thread" for None must not say so about a
    thread it simply could not read.
    """
    try:
        record = await graph_provider.get_record_by_id(record_id)
    except Exception as e:
        logger.warning(f"Failed to fetch record {record_id} from graph: {error_text(e)}")
        if raise_on_error:
            raise
        return None

    if not record:
        return None

    meta = _model_to_dict(record)
    is_reply = bool(meta.get("is_reply"))
    # Legacy fallback: thread file records still carry record_group_type only.
    if not is_reply:
        rg_type = meta.get("record_group_type")
        rg_type_str = (
            rg_type if isinstance(rg_type, str) else getattr(rg_type, "value", None)
        )
        is_reply = rg_type_str == "SLACK_THREAD"

    connector_id = meta.get("connector_id") or ""
    org_id = meta.get("org_id") or ""
    # A file shared in a thread carries neither flag, only the thread's group.
    if not is_reply and _is_slack_meta(meta):
        is_reply = _is_thread_group_external_id(meta.get("external_record_group_id"))

    # Case 1: already inside a SLACK_THREAD record group
    if is_reply:
        rg_id = meta.get("record_group_id")
        if rg_id:
            return {
                "record_group_id": rg_id,
                "external_record_group_id": meta.get("external_record_group_id"),
                "connector_id": connector_id,
                "org_id": org_id,
            }

    # Case 2: channel-level thread parent — look up the thread RG by external id.
    # A reply also sent to the channel is a channel message whose thread id
    # names its parent, so it reads its parent's thread.
    has_replies = bool(meta.get("has_replies"))
    thread_ts = meta.get("thread_id") or meta.get("external_record_id")
    channel_id = meta.get("external_record_group_id")
    broadcast_reply = (
        _is_slack_meta(meta)
        and _is_slack_ts(meta.get("thread_id"))
        and meta.get("thread_id") != meta.get("external_record_id")
    )
    if not is_reply and (has_replies or broadcast_reply) and thread_ts and channel_id and connector_id:
        ext_thread_id = f"thread_{channel_id}_{thread_ts}"
        try:
            thread_rg = await graph_provider.get_record_group_by_external_id(
                connector_id=connector_id,
                external_id=ext_thread_id,
            )
        except Exception as e:
            logger.warning(
                f"Failed to look up thread RG external_id={ext_thread_id}: {error_text(e)}"
            )
            if raise_on_error:
                raise
            return None
        if thread_rg:
            rg_dict = _model_to_dict(thread_rg)
            rg_id = rg_dict.get("id") or rg_dict.get("_key")
            if rg_id:
                return {
                    "record_group_id": rg_id,
                    "external_record_group_id": ext_thread_id,
                    "connector_id": connector_id,
                    "org_id": org_id,
                }

    return None


async def _resolve_slack_channel_record(
    record_id: str,
    graph_provider: "IGraphDBProvider",
    *,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """What a thread read needs to know about a Slack record in no single thread.

    That is a run of channel messages indexed as one record (a "burst"), a
    channel message without replies, or a file shared in the channel. Such a
    record reads as itself followed by the threads its messages started, so
    this returns its connector, org and channel, and the timestamps the graph
    already gives (a single message's own ts). None for a missing record or one
    that is not from Slack; a failed read raises when ``raise_on_error`` is set.
    """
    try:
        record = await graph_provider.get_record_by_id(record_id)
    except Exception as e:
        logger.warning(f"Failed to fetch record {record_id} from graph: {error_text(e)}")
        if raise_on_error:
            raise
        return None
    if not record:
        return None
    meta = _model_to_dict(record)
    if not _is_slack_meta(meta):
        return None
    record_type = meta.get("record_type")
    record_type = getattr(record_type, "value", record_type)
    return {
        "connector_id": meta.get("connector_id") or "",
        "org_id": meta.get("org_id") or "",
        "channel_id": meta.get("external_record_group_id") or "",
        "is_message": str(record_type or "").upper() == "MESSAGE",
        "timestamps": [
            ts for ts in (meta.get("external_record_id"), meta.get("thread_id"))
            if _is_slack_ts(ts)
        ],
    }


def _message_timestamps(record: dict[str, Any] | None) -> list[str]:
    """The timestamps of the messages a hydrated Slack record holds, those that
    show replies first. Each message is one block whose ``source_id`` is its ts."""
    if not record:
        return []
    containers = record.get("block_containers") or {}
    blocks = (
        containers.get("blocks") if isinstance(containers, dict)
        else getattr(containers, "blocks", None)
    )
    with_replies: list[str] = []
    others: list[str] = []
    for block in blocks or []:
        if isinstance(block, dict):
            ts, data = block.get("source_id"), block.get("data")
        else:
            ts, data = getattr(block, "source_id", None), getattr(block, "data", None)
        if not _is_slack_ts(ts):
            continue
        (with_replies if _REPLY_COUNT_MARKER in str(data or "") else others).append(ts)
    return with_replies + others


async def _find_thread_groups(
    timestamps: list[str],
    channel_id: str,
    connector_id: str,
    graph_provider: "IGraphDBProvider",
) -> list[dict[str, Any]]:
    """The thread groups started by the messages at ``timestamps``, oldest
    parent first. A lookup that fails raises: a thread that could not be read
    must not be reported as no thread."""
    semaphore = asyncio.Semaphore(_THREAD_LOOKUP_CONCURRENCY)

    async def lookup(ts: str) -> dict[str, Any] | None:
        external_id = f"thread_{channel_id}_{ts}"
        async with semaphore:
            group = await graph_provider.get_record_group_by_external_id(
                connector_id=connector_id,
                external_id=external_id,
            )
        if not group:
            return None
        group_dict = _model_to_dict(group)
        group_id = group_dict.get("id") or group_dict.get("_key")
        if not group_id:
            return None
        return {
            "record_group_id": group_id,
            "external_record_group_id": external_id,
            "parent_ts": ts,
        }

    found = await asyncio.gather(*(lookup(ts) for ts in timestamps))
    groups = [g for g in found if g]
    groups.sort(key=lambda g: float(g["parent_ts"]))
    return groups


def _blob_store_for(
    blob_store: BlobStorage | None,
    config_service: ConfigurationService | None,
    graph_provider: "IGraphDBProvider",
) -> BlobStorage | None:
    if blob_store is not None or config_service is None:
        return blob_store
    try:
        from app.modules.transformers.blob_storage import BlobStorage

        return BlobStorage(
            logger=logger,
            config_service=config_service,
            graph_provider=graph_provider,
        )
    except Exception as e:
        logger.warning("Slack thread tool: could not initialise BlobStorage: %s", error_text(e))
        return None


_MISSING_BLOB_ERROR = {
    "ok": False,
    "error": (
        "Slack thread tool requires blob_store, or config_service to build one. "
        "Pass config_service when creating the tool (see execute_query / agent tool_system)."
    ),
}


async def _within_scope(
    graph_provider: "IGraphDBProvider",
    ids: set[str],
    user_id: str | None,
    org_id: str,
    scope_state: dict[str, Any],
) -> set[str]:
    """Of ``ids``, those the turn's scope admits (main #4255), publications laid over it (S11), held to the turn's
    people and dates as a read by id is."""
    from app.agents.actions.knowledge_graph.ops.scope import (
        ids_by_turn_dates,
        ids_within_scope,
    )
    from app.agents.actions.knowledge_graph.ops.turn_people import ids_by_turn_people
    from app.harness.knowledge.scope_overlay import published_within_scope

    user_key = await resolve_user_key(graph_provider, user_id, org_id)
    if not user_key:
        return set()
    asked = sorted(ids)
    inside = await ids_within_scope(scope_state, graph_provider, user_key, org_id, asked, with_dates=True)
    # The read gate serves a published id only through a live publication.
    published = await published_within_scope(
        scope_state, graph_provider, user_key, org_id, [i for i in asked if i not in inside]
    )
    if published:
        # A publication lifts the place scope only: the turn's people and dates still hold.
        for gate in (ids_by_turn_people, ids_by_turn_dates):
            kept = await gate(scope_state, graph_provider, org_id, sorted(published))
            if kept is not None:
                published &= kept
    return inside | published


async def _readable_ids(
    graph_provider: "IGraphDBProvider",
    ids: set[str],
    gate: RecordReadGate,
    user_id: str | None,
    org_id: str,
    scope_state: dict[str, Any] | None,
) -> set[str]:
    """Of ``ids``, those ``gate`` lets the user read in full and the turn's scope admits."""
    allowed = await _readable(gate, sorted(ids)) if ids else set()
    if scope_state is not None and allowed:
        allowed &= await _within_scope(graph_provider, allowed, user_id, org_id, scope_state)
    return allowed


async def _read_channel_record(
    record_id: str,
    channel: dict[str, Any],
    virtual_record_id_to_result: dict[str, Any],
    graph_provider: "IGraphDBProvider",
    blob_store: "BlobStorage",
    org_id: str,
    user_id: str | None,
    gate: RecordReadGate,
    scope_state: dict[str, Any] | None,
    not_a_thread: dict[str, Any],
) -> dict[str, Any]:
    """A Slack record in no single thread, then the threads its messages started.

    The record itself is checked before it is read, and every reply goes
    through the same read gate and scope check as a thread read; replies the
    user may not see are left out without a trace.
    """
    if record_id not in await _readable_ids(
        graph_provider, {record_id}, gate, user_id, org_id, scope_state,
    ):
        return not_a_thread

    from app.modules.retrieval.selection_scope import connection_sources_of

    limit = connection_sources_of((scope_state or {}).get("filters"))
    own = await _fetch_record_by_id(
        record_id,
        graph_provider=graph_provider,
        blob_store=blob_store,
        org_id=org_id,
        virtual_record_id_to_result=virtual_record_id_to_result,
        connection_sources=limit,
    )
    in_record = _message_timestamps(own)
    timestamps = list(dict.fromkeys(channel.get("timestamps", []) + in_record))[:MAX_MESSAGES_CHECKED]

    groups: list[dict[str, Any]] = []
    if channel.get("is_message") and channel.get("channel_id") and channel.get("connector_id") and timestamps:
        try:
            groups = await _find_thread_groups(
                timestamps, channel["channel_id"], channel["connector_id"], graph_provider,
            )
        except Exception as e:
            logger.error(f"Looking up the threads of record {record_id} failed: {error_text(e)}")
            return {"ok": False, "error": f"Failed to look up the threads of this record: {e}"}
    read_groups, unread_groups = groups[:MAX_THREADS_PER_RECORD], groups[MAX_THREADS_PER_RECORD:]

    listings: list[tuple[dict[str, Any], list[Any]]] = []
    for group in read_groups:
        try:
            listed = await graph_provider.get_records_by_record_group(
                record_group_id=group["record_group_id"],
                connector_id=channel["connector_id"],
                org_id=org_id,
                depth=0,
            )
        except Exception as e:
            logger.error(
                f"get_records_by_record_group failed for thread {group['record_group_id']}: {error_text(e)}"
            )
            return {"ok": False, "error": f"Failed to list thread records: {e}"}
        listings.append((group, list(listed or [])))

    reply_ids = {
        rid for _, listed in listings for r in listed
        if (rid := _record_key(r)) and rid != record_id
    }
    allowed = (
        await _readable_ids(graph_provider, reply_ids, gate, user_id, org_id, scope_state)
        if reply_ids else set()
    )

    found_records: list[dict[str, Any]] = [own] if own else []
    skipped: list[str] = [] if own else [record_id]
    threads: list[dict[str, Any]] = []
    for group, listed in listings:
        replies: list[dict[str, Any]] = []
        for r in listed:
            rid = _record_key(r)
            if not rid or rid == record_id or rid not in allowed:
                continue
            record = await _fetch_record_by_id(
                rid,
                graph_provider=graph_provider,
                blob_store=blob_store,
                org_id=org_id,
                virtual_record_id_to_result=virtual_record_id_to_result,
                connection_sources=limit,
            )
            if record:
                replies.append(record)
            else:
                skipped.append(rid)
        if not replies:
            continue
        replies.sort(key=lambda r: r.get("source_created_at") or 0)
        found_records.extend(replies)
        threads.append({
            "thread_record_group_id": group["record_group_id"],
            "thread_external_record_group_id": group["external_record_group_id"],
            "record_count": len(replies),
        })

    from app.utils.chat_helpers import (
        enrich_read_records_with_address_links,
        keep_record_text_inside_connection,
    )

    await enrich_read_records_with_address_links(
        found_records, graph_provider, org_id, user_id=user_id, connection_sources=limit,
        admit_ids=_turn_admission(scope_state, graph_provider, org_id),
    )
    await keep_record_text_inside_connection(
        found_records, graph_provider, user_id or "", org_id, limit,
        admit_ids=_turn_admission(scope_state, graph_provider, org_id),
    )

    if threads:
        messages = max(len(in_record), 1)
        note = (
            f"This record holds {messages} Slack message{'s' if messages != 1 else ''}; "
            f"{len(threads)} of them started a thread. The record comes first, then "
            f"each thread's replies, oldest first."
        )
    elif own is None:
        note = (
            "This record's content could not be loaded, so the threads of its "
            "messages could not be looked up."
        )
    else:
        note = (
            "No replies: no message in this record has replies you can read in the "
            "index, so the record is returned on its own."
        )
    if unread_groups:
        # Said whatever came before it: threads past the bound were not
        # looked at, so "no replies" holds only for the threads that were.
        note += f" {len(unread_groups)} more thread(s) of this record were not read."

    logger.info(
        "Read Slack record %s with %d thread(s): %d records returned, %d skipped",
        record_id, len(threads), len(found_records), len(skipped),
    )

    _note_shown_records(found_records)
    return {
        "ok": True,
        "records": found_records,
        "record_count": len(found_records),
        "thread_record_group_id": None,
        "thread_external_record_group_id": None,
        "threads": threads,
        "threads_not_read": len(unread_groups),
        "skipped_record_ids": skipped,
        "note": note,
    }


async def _fetch_thread_records_impl(
    record_id: str,
    virtual_record_id_to_result: Dict[str, Any],
    graph_provider: Optional["IGraphDBProvider"] = None,
    blob_store: Optional["BlobStorage"] = None,
    org_id: Optional[str] = None,
    config_service: Optional["ConfigurationService"] = None,
    gate: RecordReadGate | None = None,
    user_id: str | None = None,
    scope_state: dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """Resolve the thread RG for the given record and return the records in it
    the user may access and the turn's scope (``scope_state``) admits.

    A Slack record in no single thread (a run of channel messages, a message
    without replies) returns itself, then the replies of the threads its
    messages started; see :func:`_read_channel_record`.

    Returned records are built through the same `chat_helpers.get_record` pipeline
    used for first-pass retrieval, so their `block_containers`, `context_metadata`
    and graph-derived fields match what other tools / the LLM already see.

    ``blob_store`` may be omitted on deep-agent runs where tools are built before
    retrieval mutates state; when ``config_service`` and ``graph_provider`` are set,
    a ``BlobStorage`` instance is created on demand (same pattern as ``execute_query``).

    ``record_id`` comes from the model, so it is untrusted, and the thread's records are written into the
    request's record map: only records ``gate`` (the requesting user, as ``fetch_full_record`` checks them)
    may read in full and the turn's scope admits are returned. A record the user may not read reads as one
    that is not in a thread.
    """
    if not graph_provider:
        return {
            "ok": False,
            "error": "Slack thread tool requires graph_provider (graph DB).",
        }
    not_a_thread = {
        "ok": False,
        "error": (
            f"Record '{record_id}' is not part of a Slack thread "
            f"(no SLACK_THREAD record group found). Pass the Record ID of a Slack "
            f"message or thread reply."
        ),
    }
    # Built here when the caller passed none, as fetch_full_record's reader does: the record-read route
    # (thread mode) calls this with the user only, and without a gate every read was "not a thread".
    if gate is None and org_id and user_id:
        gate = RecordReadGate(graph_provider, org_id, user_id)
    if gate is None or not await _opens(gate, record_id):
        return not_a_thread

    effective_org = (org_id or "").strip()
    if not effective_org:
        return {
            "ok": False,
            "error": "Slack thread tool could not determine org_id from the chat.",
        }

    resolved = await _resolve_thread_record_group(record_id, graph_provider)
    if not resolved:
        channel = await _resolve_slack_channel_record(record_id, graph_provider)
        if not channel or channel.get("org_id") != effective_org:
            return not_a_thread
        effective_blob = _blob_store_for(blob_store, config_service, graph_provider)
        if effective_blob is None:
            return dict(_MISSING_BLOB_ERROR)
        return await _read_channel_record(
            record_id,
            channel,
            virtual_record_id_to_result,
            graph_provider=graph_provider,
            blob_store=effective_blob,
            org_id=effective_org,
            user_id=user_id,
            gate=gate,
            scope_state=scope_state,
            not_a_thread=not_a_thread,
        )
    if resolved.get("org_id") != effective_org:
        return not_a_thread

    effective_blob = _blob_store_for(blob_store, config_service, graph_provider)
    if effective_blob is None:
        return dict(_MISSING_BLOB_ERROR)

    thread_rg_id = resolved["record_group_id"]
    connector_id = resolved["connector_id"]

    try:
        thread_records = await graph_provider.get_records_by_record_group(
            record_group_id=thread_rg_id,
            connector_id=connector_id,
            org_id=effective_org,
            depth=0,
        )
    except Exception as e:
        logger.error(f"get_records_by_record_group failed for thread {thread_rg_id}: {error_text(e)}")
        return {"ok": False, "error": f"Failed to list thread records: {e}"}

    if scope_state is not None:
        # The turn's scope bounds the thread too (main #4255): a record outside it reads as not in a thread.
        inside = await _within_scope(
            graph_provider, {rid for r in thread_records or [] if (rid := _record_key(r))} | {record_id},
            user_id, effective_org, scope_state,
        )
        if record_id not in inside:
            return not_a_thread
        thread_records = [r for r in thread_records if _record_key(r) in inside]

    if not thread_records:
        return {
            "ok": True,
            "records": [],
            "record_count": 0,
            "thread_record_group_id": thread_rg_id,
            "thread_external_record_group_id": resolved.get("external_record_group_id"),
        }

    from app.modules.retrieval.selection_scope import connection_sources_of

    limit = connection_sources_of((scope_state or {}).get("filters"))
    found_records: List[Dict[str, Any]] = []
    skipped: List[str] = []

    metas = [_model_to_dict(r) for r in thread_records]
    thread_ids = [rid for rid in (meta.get("id") or meta.get("_key") for meta in metas) if rid]
    readable = await _readable(gate, thread_ids)
    for rid in thread_ids:
        if rid not in readable:
            # Left out without a trace: listing it would tell the model a record it may not read exists.
            continue

        record = await _fetch_record_by_id(
            rid,
            graph_provider=graph_provider,
            blob_store=effective_blob,
            org_id=effective_org,
            virtual_record_id_to_result=virtual_record_id_to_result,
            connection_sources=limit,
        )
        if record:
            found_records.append(record)
        else:
            skipped.append(rid)

    # Chronological order — easiest for the LLM to reason about a thread.
    found_records.sort(key=lambda r: r.get("source_created_at") or 0)

    # A reply that pasted a pull request's or a ticket's link shows it, with
    # whether and when it merged or closed.
    from app.utils.chat_helpers import (
        enrich_read_records_with_address_links,
        keep_record_text_inside_connection,
    )

    await enrich_read_records_with_address_links(
        found_records, graph_provider, effective_org, user_id=user_id, connection_sources=limit,
        admit_ids=_turn_admission(scope_state, graph_provider, effective_org),
    )
    await keep_record_text_inside_connection(
        found_records, graph_provider, user_id or "", effective_org, limit,
        admit_ids=_turn_admission(scope_state, graph_provider, effective_org),
    )

    logger.info(
        "Fetched Slack thread %s: %d records returned, %d skipped (input record_id=%s)",
        thread_rg_id, len(found_records), len(skipped), record_id,
    )

    _note_shown_records(found_records)
    return {
        "ok": True,
        "records": found_records,
        "record_count": len(found_records),
        "thread_record_group_id": thread_rg_id,
        "thread_external_record_group_id": resolved.get("external_record_group_id"),
        "skipped_record_ids": skipped,
    }


async def _opens(gate: RecordReadGate, record_id: str) -> bool:
    """A record the user may read in full: their own, or under a ``full`` publication."""
    return record_id in await _readable(gate, [record_id])


async def _readable(gate: RecordReadGate, record_ids: list[str]) -> set[str]:
    """The ids the user may read in full, decided in one batch. A check the graph could not answer propagates
    (main #6059): answering "not a thread" or "not readable" for a thread it simply could not read would be wrong,
    and the tool's result then carries the error's fixed text, never the driver's."""
    decided = await gate.decide_many(record_ids)
    return {rid for rid, decision in decided.items() if decision in ("own", "published_full")}


def create_fetch_slack_thread_tool(
    virtual_record_id_to_result: Dict[str, Any],
    org_id: Optional[str] = None,
    graph_provider: Optional["IGraphDBProvider"] = None,
    blob_store: Optional["BlobStorage"] = None,
    config_service: Optional["ConfigurationService"] = None,
    tool_state: Optional[Dict[str, Any]] = None,
    user_id: str | None = None,
    caller_user_id: str | None = None,
) -> Callable:
    """Factory for the fetch_slack_thread tool with runtime deps injected.

    Args:
        virtual_record_id_to_result: Shared map of vrid -> built record dict.
            Newly fetched thread records are inserted here so subsequent tool
            calls (e.g. fetch_full_record) reuse the same instances.
        org_id: Organization ID for blob/graph lookups.
        graph_provider: Graph DB provider for record + RG resolution.
        blob_store: Blob storage for fetching record content.
        config_service: When ``blob_store`` is None (e.g. deep agent tools cached
            before retrieval), used to construct ``BlobStorage`` on each call.
        tool_state: The same mutable `ChatState`/`AgentContext.tool_state`
            dict retrieval/knowledge-graph tools share — kept by reference
            (not copied) so the `record_id_shortener` a search call creates
            *after* this tool is built is still visible here. TEMPORARY
            token-savings experiment — see `RecordIdShortener` in
            `utils/chat_helpers.py`. Slack records go through the same
            retrieval-block shortening as everything else, so a `record_id`
            copied from context may be a short "R<n>" label.
        user_id: The retrieval principal; without one no thread is read.
        caller_user_id: A service-account agent's caller (see ``RecordReadGate``).
    """

    @tool("fetch_slack_thread", args_schema=FetchSlackThreadArgs)
    async def fetch_slack_thread_tool(
        record_id: str,
        reason: str = "Fetching full Slack thread to see all replies in context",
    ) -> Dict[str, Any]:
        """Fetch every record belonging to a Slack thread.

        Reads indexed `SLACK_THREAD` records from the knowledge base — no live
        API call is made. Use this when the conversation context shows a Slack
        thread record (isReply=True), a channel message, or a run of channel
        messages showing "Reply Count: N", and you need the full back-and-forth
        to answer the question. A record holding several channel messages comes
        back first, followed by the replies of each thread its messages started;
        a message without replies comes back on its own, with a `note` saying so.

        For surrounding channel history (before/after a message), use
        `fetch_slack_nearby_messages` instead. To get live replies not yet
        indexed or to reply/react, use the live Slack toolset tools such as
        `slack__get_thread_replies`.

        Pass the exact Record ID value shown in the context (may be a short
        label such as "R3"). The tool will:
          1. Resolve the SLACK_THREAD RecordGroup the record belongs to.
          2. Return the records that BELONGS_TO that group (thread-burst
             MessageRecords + dependent FileRecords) the user may access,
             in chronological order.
          3. Hydrate them through the same pipeline as first-pass retrieval,
             so block_containers, context_metadata and metadata fields all
             match the records you already see.

        Args:
            record_id: Record ID of any Slack message record or thread reply.
            reason: Brief explanation of why the thread expansion is needed.

        Returns:
            {
                "ok": true,
                "records": [...],
                "record_count": N,
                "thread_record_group_id": "...",
                "thread_external_record_group_id": "thread_<channel>_<ts>",
                "skipped_record_ids": [...],
                "threads": [...], "note": "..."   # for a record in no single thread
            }
            or {"ok": false, "error": "..."}.
        """
        try:
            if tool_state is not None:
                record_id_shortener = tool_state.get("record_id_shortener")
                if record_id_shortener is not None:
                    record_id = record_id_shortener.resolve(record_id)
            gate = (
                RecordReadGate(graph_provider, org_id, user_id, caller_user_id=caller_user_id)
                if graph_provider is not None and org_id and user_id
                else None
            )
            return await _fetch_thread_records_impl(
                record_id=record_id,
                virtual_record_id_to_result=virtual_record_id_to_result,
                graph_provider=graph_provider,
                blob_store=blob_store,
                org_id=org_id,
                config_service=config_service,
                gate=gate,
                user_id=user_id,
                scope_state=tool_state,
            )
        except Exception as e:
            logger.exception("fetch_slack_thread_tool failed")
            return {"ok": False, "error": f"Failed to fetch Slack thread: {e}"}

    return fetch_slack_thread_tool
