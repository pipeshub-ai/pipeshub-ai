"""
Utilities for resolving user-uploaded attachments into LangChain multimodal
content blocks and injecting them into LLM messages.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.modules.artifacts.reader import record_artifact_reader
from app.modules.authz.chat_content_access import get_chat_content_access
from app.modules.retrieval.selection_scope import outside_connection, resolve_user_key
from app.services.graph_db.record_choice import keep_smallest
from app.utils.attachment_mime_types import DOC_ATTACHMENT_MIME_TYPES
from app.utils.chat_helpers import ImageBudget, is_base64_image
from app.utils.citation_fields import mark_fetched
from app.utils.error_class import error_text
from app.utils.image_admission import (
    ImageAdmission,
    ImageCandidate,
    ImageOrigin,
    admission_from_state,
)
from app.utils.record_access import attachment_reader_id, caller_can_read_virtual_record

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.utils.chat_helpers import CitationRefMapper
    from app.utils.render_budget import RecordRenderOutcome, RenderBudget

# Base64 data-URI prefixes accepted by the multimodal LLM providers we support.
_SUPPORTED_IMAGE_PREFIXES: tuple[str, ...] = (
    "data:image/png",
    "data:image/jpeg",
    "data:image/jpg",
    "data:image/webp",
)


def is_chat_attachment(record: dict | None, org_id: str) -> bool:
    """Whether ``record`` is a file uploaded to a chat of ``org_id``."""
    return (
        bool(record)
        and record.get("orgId") == org_id
        and record.get("origin") == "UPLOAD"
        and record.get("connectorId") == f"attachments_{org_id}"
    )


async def _chat_attachments_readable(
    graph_provider: "IGraphDBProvider",
    vrids: set[str],
    *,
    org_id: str,
    user_id: str,
    conversation_id: str | None,
    acl_version: int | None,
) -> dict[str, str]:
    """The chat attachments among ``vrids`` the installed `ChatContentAccess`
    lets the user read, as ``{virtualRecordId: recordId}``."""
    access = get_chat_content_access()
    rows = await graph_provider.get_nodes_by_field_in(
        CollectionNames.RECORDS.value, "virtualRecordId", sorted(vrids),
        return_fields=["id", "virtualRecordId", "orgId", "origin", "connectorId"],
        raise_on_error=True,
    )
    readable: dict[str, str] = {}
    for row in rows or []:
        record_id, vrid = row.get("id") or row.get("_key"), row.get("virtualRecordId")
        if (
            record_id and (vrid not in readable or record_id < readable[vrid]) and is_chat_attachment(row, org_id)
            and await access.can_read_chat_content(
                graph_provider, user_id=user_id, org_id=org_id, record=record_id,
                conversation_id=conversation_id, acl_version=acl_version,
            )
        ):
            keep_smallest(readable, vrid, record_id)  # the smallest copy the reader may read, whatever order the rows come in
    return readable


async def keep_accessible_attachments(
    graph_provider: "IGraphDBProvider",
    *,
    org_id: str,
    user_id: str | None,
    is_service_account: bool,
    attachments: list[dict[str, Any]],
    previous_conversations: list[dict[str, Any]],
    logger: logging.Logger,
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    conversation_id: str | None = None,
    acl_version: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """This turn's attachments and the history's, without those whose record the
    user may not access.

    They arrive from the client by ``virtualRecordId`` and every resolver reads
    them from blob storage checking the org only. Each kept attachment's
    ``recordId`` is replaced by the record the check found for its
    ``virtualRecordId``: the client's copy is never trusted, since the tools
    read an attached ``recordId`` past the turn's scope. A service account has
    no User node to check, so it keeps only this org's chat attachments. A
    connected app limited to ``connection_sources`` keeps only the records
    inside its limit, and chat uploads, which are part of the question. A chat
    attachment the graph grants the user nothing on (another member's file in
    a shared chat) is left to the installed `ChatContentAccess`, for this chat
    and ``acl_version``, as every later read of it is.
    """
    history_attachments = [a for conv in previous_conversations or [] for a in conv.get("attachments") or []]
    vrids = {a.get("virtualRecordId") for a in [*(attachments or []), *history_attachments]} - {None, ""}

    record_by_vrid: dict[str, str] = {}
    if vrids and is_service_account:
        rows = await graph_provider.get_nodes_by_field_in(
            CollectionNames.RECORDS.value, "virtualRecordId", sorted(vrids),
            return_fields=["id", "virtualRecordId", "orgId", "origin", "connectorId"],
            raise_on_error=True,
        )
        for row in rows or []:
            record_id = row.get("id") or row.get("_key")
            if record_id and is_chat_attachment(row, org_id):
                # The smallest record id, as the access check and the graph providers name it, whatever order the rows come in.
                keep_smallest(record_by_vrid, row["virtualRecordId"], record_id)
    elif vrids:
        user_key = await resolve_user_key(graph_provider, user_id, org_id) if user_id else None
        # A failed check raises: answering as if nothing were attached would hide
        # the outage from the user.
        if user_key:
            record_by_vrid = dict((await graph_provider.check_access(
                user_key, org_id, virtual_record_ids=vrids,
            )).records_by_vrid)
        if user_id and (ungranted := vrids - record_by_vrid.keys()):
            record_by_vrid |= await _chat_attachments_readable(
                graph_provider, ungranted, org_id=org_id, user_id=user_id,
                conversation_id=conversation_id, acl_version=acl_version,
            )

    if connection_sources is not None and record_by_vrid:
        outside = await outside_connection(
            graph_provider, user_id or "", org_id, record_by_vrid.values(), connection_sources,
        )
        if outside:
            rows = await graph_provider.get_nodes_by_field_in(
                CollectionNames.RECORDS.value, "id", sorted(outside),
                return_fields=["id", "orgId", "origin", "connectorId"], raise_on_error=True,
            )
            outside -= {row.get("id") or row.get("_key") for row in rows or [] if is_chat_attachment(row, org_id)}
            record_by_vrid = {vrid: rid for vrid, rid in record_by_vrid.items() if rid not in outside}

    def keep(items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        return [
            {**a, "recordId": record_by_vrid[a["virtualRecordId"]]}
            for a in items or []
            if a.get("virtualRecordId") in record_by_vrid
        ]

    kept = keep(attachments)
    dropped = len(attachments or []) - len(kept) + len(history_attachments) - len(keep(history_attachments))
    if dropped:
        logger.warning("Dropped %d attachment(s) the user may not access", dropped)
    return kept, [
        {**conv, "attachments": keep(conv["attachments"])} if conv.get("attachments") else conv
        for conv in previous_conversations or []
    ]


async def resolve_attachments(
    attachments: list[dict[str, Any]],
    blob_store: Any,
    org_id: str,
    is_multimodal_llm: bool,
    logger: logging.Logger,
    ref_mapper: Any = None,
    out_records: dict[str, dict[str, Any]] | None = None,
    image_budget: ImageBudget | None = None,
    image_admission: "ImageAdmission | None" = None,
    user_id: str | None = None,
    graph_provider: Any = None,
    is_service_account: bool = False,
    render_budget: "RenderBudget | None" = None,
    outcomes: "list[RecordRenderOutcome] | None" = None,
    conversation_id: str | None = None,
    acl_version: int | None = None,
) -> list[dict[str, Any]]:
    """Fetch user-uploaded attachments and return LangChain content blocks.

    For multimodal-capable LLMs each image attachment becomes an
    ``{"type": "image_url", ...}`` block.  For non-multimodal LLMs a plain
    text hint ``[Image attached: filename]`` is inserted so the model is at
    least aware that an image was provided.

    PDF, TXT/MD/MDX, DOCX, XLSX, CSV, and TSV attachments are all resolved via
    ``record_to_message_content``, which handles both OCR-rasterised (image
    blocks) and text-extracted (text blocks) documents, forwarding the same
    ``is_multimodal_llm`` flag so image blocks are only emitted when the LLM
    supports vision.

    Any other attachment type is skipped.

    Args:
        attachments: List of attachment metadata dicts from the request.
        blob_store: BlobStorage instance (may be None; function handles it).
        org_id: Organisation ID used for scoped storage access.
        is_multimodal_llm: Whether the configured LLM supports image inputs.
        logger: Logger instance.

        render_budget: Characters the documents may render into, split
            across them (see `render_attachment_record`). None renders each
            document in full.
        outcomes: Receives each budgeted document's `RecordRenderOutcome`.

    Returns:
        List of LangChain content-dict blocks ready to be inserted into a
        ``HumanMessage(content=[...])`` list.
    """
    if not attachments:
        return []
    docs_left = sum(
        1 for att in attachments
        if (att.get("mimeType") or "").lower() in DOC_ATTACHMENT_MIME_TYPES and att.get("virtualRecordId")
    )

    if image_budget is None:
        image_budget = ImageBudget()
    admission = image_admission if image_admission is not None else admission_from_state(
        {"image_budget": image_budget},
    )

    blocks: list[dict[str, Any]] = []

    for att in attachments:
        mime_type: str = att.get("mimeType", "")
        record_name: str = att.get("recordName", "unknown")
        virtual_record_id: str | None = att.get("virtualRecordId")

        if not virtual_record_id:
            logger.warning("Attachment missing virtualRecordId: %s", record_name)
            continue

        mime_lower = mime_type.lower()
        is_image = mime_lower.startswith("image/")
        is_document = mime_lower in DOC_ATTACHMENT_MIME_TYPES

        if not is_image and not is_document:
            logger.debug(
                "Skipping unsupported attachment type: %s (%s)", record_name, mime_type
            )
            continue

        if is_image:
            if not is_multimodal_llm:
                blocks.append(
                    {"type": "text", "text": f"[Image attached by user: {record_name}]\n"}
                )
                continue

            img_content, ref_mapper = await _resolve_attachment_content(
                blob_store=blob_store,
                virtual_record_id=virtual_record_id,
                org_id=org_id,
                record_name=record_name,
                is_multimodal_llm=True,
                ref_mapper=ref_mapper,
                out_records=out_records,
                logger=logger,
                unavailable_log_msg="blob_store not available; cannot resolve image attachment %s",
                fallback_block={"type": "text", "text": f"[Image attached by user: {record_name}]\n"},
                empty_content_fallback=lambda record: _extract_image_blocks(
                    record, record_name, logger, image_budget,
                    image_admission=admission,
                ),
                image_budget=image_budget,
                image_admission=admission,
                user_id=user_id,
                graph_provider=graph_provider,
                is_service_account=is_service_account,
                conversation_id=conversation_id,
                acl_version=acl_version,
            )
            if img_content:
                blocks.extend(img_content)
            else:
                logger.debug("No image blocks found in record for %s; skipping", record_name)

        elif is_document:
            doc_content, ref_mapper = await _resolve_attachment_content(
                blob_store=blob_store,
                virtual_record_id=virtual_record_id,
                org_id=org_id,
                record_name=record_name,
                is_multimodal_llm=is_multimodal_llm,
                ref_mapper=ref_mapper,
                out_records=out_records,
                logger=logger,
                unavailable_log_msg="blob_store not available; cannot resolve attachment %s",
                fallback_block={"type": "text", "text": f"[Document attached by user: {record_name}]\n"},
                image_budget=image_budget,
                image_admission=admission,
                user_id=user_id,
                graph_provider=graph_provider,
                is_service_account=is_service_account,
                render_budget=render_budget,
                docs_left=docs_left,
                outcomes=outcomes,
                conversation_id=conversation_id,
                acl_version=acl_version,
            )
            docs_left -= 1
            if doc_content:
                blocks.extend(doc_content)
            else:
                logger.debug("No content blocks found in record for %s; skipping", record_name)

    return blocks


async def _resolve_attachment_content(
    *,
    blob_store: Any,
    virtual_record_id: str,
    org_id: str,
    record_name: str,
    is_multimodal_llm: bool,
    ref_mapper: Any,
    out_records: dict[str, dict[str, Any]] | None,
    logger: logging.Logger,
    unavailable_log_msg: str,
    fallback_block: dict[str, Any],
    empty_content_fallback: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
    image_budget: ImageBudget | None = None,
    image_admission: "ImageAdmission | None" = None,
    user_id: str | None = None,
    graph_provider: Any = None,
    is_service_account: bool = False,
    render_budget: "RenderBudget | None" = None,
    docs_left: int = 1,
    outcomes: "list[RecordRenderOutcome] | None" = None,
    conversation_id: str | None = None,
    acl_version: int | None = None,
) -> tuple[list[dict[str, Any]], Any]:
    """Fetch a stored attachment record and convert it via ``record_to_message_content``.

    Shared by the image and document branches of ``resolve_attachments``: both
    fetch the record from ``blob_store``, cache it in ``out_records``, and
    convert it under an identical try/except + logging shape. Returns
    ``(blocks, ref_mapper)``; ``blocks`` is ``[fallback_block]`` when
    ``blob_store`` is unavailable, or ``[]`` if the record can't be fetched or
    resolution fails.
    """
    if blob_store is None:
        logger.warning(unavailable_log_msg, record_name)
        return [fallback_block], ref_mapper

    if not await caller_can_read_virtual_record(
        graph_provider,
        user_id=user_id,
        org_id=org_id,
        virtual_record_id=virtual_record_id,
        logger=logger,
        is_service_account=is_service_account,
        conversation_id=conversation_id,
        acl_version=acl_version,
    ):
        return [], ref_mapper

    try:
        record = await record_artifact_reader(blob_store).read_record(
            virtual_record_id, org_id,
        )
        if not record:
            logger.warning(
                "Could not fetch attachment record for virtualRecordId=%s (%s)",
                virtual_record_id,
                record_name,
            )
            return [], ref_mapper

        mark_fetched(record)
        if out_records is not None:
            out_records[virtual_record_id] = record

        content, ref_mapper = render_attachment_record(
            record, ref_mapper=ref_mapper, is_multimodal_llm=is_multimodal_llm,
            image_budget=image_budget,
            image_admission=image_admission,
            image_origin=ImageOrigin.ATTACHMENT,
            render_budget=render_budget,
            docs_left=docs_left,
            outcomes=outcomes,
            logger=logger,
        )
        if not content and empty_content_fallback is not None:
            content = empty_content_fallback(record)
        return content, ref_mapper
    except Exception as exc:
        logger.warning(
            "Failed to resolve attachment %s (vrid=%s): %s",
            record_name,
            virtual_record_id,
            error_text(exc),
            exc_info=True,
        )
        return [], ref_mapper


def render_attachment_record(
    record: dict[str, Any],
    *,
    ref_mapper: "CitationRefMapper | None",
    is_multimodal_llm: bool,
    image_budget: ImageBudget | None,
    image_admission: "ImageAdmission | None",
    image_origin: ImageOrigin,
    render_budget: "RenderBudget | None",
    docs_left: int,
    outcomes: "list[RecordRenderOutcome] | None",
    logger: logging.Logger,
) -> tuple[list[dict[str, Any]], "CitationRefMapper"]:
    """`record_to_message_content` for an attachment, within `render_budget`.

    The record gets an equal share of what is left among the `docs_left`
    documents still to render; one that needs less leaves the rest to the
    ones after it. A record cut short ends with the renderer's note saying
    where it stopped and how to read on with `knowledgegraph__fetch_record`.
    """
    from app.utils.chat_helpers import record_to_message_content

    if render_budget is not None:
        render_budget.allot(
            attachment_record_key(record), render_budget.call_chars_remaining // max(docs_left, 1),
        )
    content, ref_mapper = record_to_message_content(
        record, ref_mapper=ref_mapper, is_multimodal_llm=is_multimodal_llm,
        image_budget=image_budget,
        image_admission=image_admission,
        image_origin=image_origin,
        budget=render_budget,
    )
    if render_budget is not None:
        outcome = render_budget.outcome(attachment_record_key(record))
        if outcomes is not None:
            outcomes.append(outcome)
        if not outcome.complete:
            logger.warning(
                "attachment_truncated record_id=%s chars_shown=%d blocks_shown=%d stopped_at_block=%s",
                outcome.record_id, outcome.chars_rendered, outcome.blocks_rendered, outcome.stopped_at_block,
            )
    return content, ref_mapper


def attachment_record_key(record: dict[str, Any]) -> str:
    """The key `record_to_message_content` accounts a record under in its budget."""
    return str(record.get("id") or record.get("virtual_record_id") or "")


def _extract_image_blocks(
    record: dict[str, Any],
    record_name: str,
    logger: logging.Logger,
    image_budget: ImageBudget | None = None,
    image_admission: "ImageAdmission | None" = None,
) -> list[dict[str, Any]]:
    """Extract ``image_url`` content blocks from a stored record dict.

    The record schema (mirrored from `chat_helpers.get_message_content`) is::

        record["block_containers"]["blocks"][i]["type"] == "image"
        record["block_containers"]["blocks"][i]["data"]["uri"] == "data:image/...;base64,..."

    Older records may store blocks directly under ``record["blocks"]``; both
    layouts are handled here. Respects the shared conversation-wide
    ``image_budget`` (defaults to a fresh, effectively-unbounded one when not
    supplied) the same way ``record_to_message_content`` does, so this
    fallback path — only reached when that function returns zero content for
    an image record — cannot bypass the 50-image cap.
    """
    result: list[dict[str, Any]] = []
    if image_budget is None:
        image_budget = ImageBudget()
    admission = image_admission if image_admission is not None else admission_from_state(
        {"image_budget": image_budget},
    )

    block_containers = record.get("block_containers")
    if isinstance(block_containers, dict):
        raw_blocks = block_containers.get("blocks", []) or []
    else:
        # Legacy fallback: blocks at the top level of the record.
        raw_blocks = record.get("blocks", []) or []

    for block in raw_blocks:
        if not isinstance(block, dict):
            continue

        if block.get("type") != "image":
            continue

        data = block.get("data")
        if not isinstance(data, dict):
            continue

        uri: str | None = data.get("uri")
        if not uri:
            continue

        if uri.startswith(("https://", "http://")) or uri.startswith(_SUPPORTED_IMAGE_PREFIXES):
            # ATTACHMENT origin: the user uploaded this deliberately, so it
            # outranks anything retrieval found and skips the size prefilter.
            outcome = admission.admit([
                ImageCandidate(
                    ref="",
                    data_uri=uri,
                    origin=ImageOrigin.ATTACHMENT,
                    block_index=int(block.get("index") or 0),
                ),
            ])
            if outcome.admitted:
                # The admitted candidate, not `uri`: admission downscales an
                # image that exceeds the model's per-image limits, and sending
                # the source bytes would discard that.
                result.append({
                    "type": "image_url",
                    "image_url": {"url": outcome.admitted[0].data_uri},
                })
            else:
                logger.debug(
                    "Skipping image from %s: %s",
                    record_name,
                    outcome.degraded[0].reason.value if outcome.degraded else "not admitted",
                )
        else:
            logger.debug(
                "Skipping image with unsupported URI format from %s: %.80s",
                record_name,
                uri,
            )

    return result


def resolve_attachment_blocks_simple(
    record: dict[str, Any],
    is_multimodal_llm: bool,
) -> list[dict[str, Any]]:
    """Extract content blocks from a PDF record using simple block iteration.

    Unlike ``record_to_message_content`` (which wraps blocks with citation IDs,
    block indices, and Jinja templates), this produces plain text and image_url
    blocks suitable for sub-agent context where citation metadata is unnecessary.

    Handles ``text``, ``table_row``, and (when multimodal) ``image`` block types.
    """
    blocks: list[dict[str, Any]] = []
    raw_blocks = (record.get("block_containers") or {}).get("blocks") or []
    for blk in raw_blocks:
        blk_type = blk.get("type")
        data = blk.get("data", "")
        if blk_type == "text":
            if isinstance(data, str) and data.strip():
                blocks.append({"type": "text", "text": data})
        elif blk_type == "table_row":
            if isinstance(data, dict):
                row_text = data.get("row_natural_language_text", "")
                if row_text:
                    blocks.append({"type": "text", "text": row_text})
        elif blk_type == "image" and is_multimodal_llm:
            if isinstance(data, dict):
                image_uri = data.get("uri", "")
                if image_uri and is_base64_image(image_uri):
                    blocks.append({"type": "image_url", "image_url": {"url": image_uri}})
    return blocks


async def ensure_attachment_blocks(state: dict, logger: logging.Logger) -> list:
    """Lazily resolve user attachments into multimodal content blocks.

    Fetches image data for each attachment and caches the result on
    ``state["resolved_attachment_blocks"]`` so subsequent nodes can reuse
    the blocks without re-fetching.  Returns the list of blocks (may be empty).

    This function is safe to call from any agent node — it is a no-op when
    blocks have already been resolved or when there are no attachments.
    """
    if state.get("resolved_attachment_blocks") is not None:
        return state["resolved_attachment_blocks"]

    raw_attachments = state.get("attachments") or []
    if not raw_attachments:
        state["resolved_attachment_blocks"] = []
        return []

    try:
        blob_store = state.get("blob_store")
        if blob_store is None:
            from app.modules.transformers.blob_storage import (
                BlobStorage,
            )

            blob_store = BlobStorage(
                logger=logger,
                config_service=state.get("config_service"),
                graph_provider=state.get("graph_provider"),
            )
            state["blob_store"] = blob_store

        ref_mapper = state.get("citation_ref_mapper")
        if ref_mapper is None:
            from app.utils.chat_helpers import CitationRefMapper
            ref_mapper = CitationRefMapper()
            state["citation_ref_mapper"] = ref_mapper

        attachment_records: dict[str, dict[str, Any]] = {}
        # Shared with retrieval/prefetch/citations/history-replay via the
        # SAME `state["image_budget"]` instance (see `context.py`'s
        # `_seed_tool_state`) so attachment images debit the one
        # conversation-wide 50-image cap instead of an independent budget.
        image_budget = state.setdefault("image_budget", ImageBudget())
        blocks = await resolve_attachments(
            attachments=raw_attachments,
            blob_store=blob_store,
            org_id=state.get("org_id", ""),
            is_multimodal_llm=state.get("is_multimodal_llm", False),
            logger=logger,
            ref_mapper=ref_mapper,
            out_records=attachment_records,
            image_budget=image_budget,
            image_admission=admission_from_state(state),
            user_id=attachment_reader_id(state.get("user_id") or "", state.get("user_info")) or "",
            graph_provider=state.get("graph_provider"),
            is_service_account=bool(state.get("is_service_account")),
        )

        if attachment_records:
            vrmap = state.get("virtual_record_id_to_result")
            if not isinstance(vrmap, dict):
                vrmap = {}
                state["virtual_record_id_to_result"] = vrmap
            for vrid, rec in attachment_records.items():
                # Don't clobber a richer pre-existing record (e.g. one already populated by retrieval).
                if vrid not in vrmap:
                    vrmap[vrid] = rec
    except Exception as exc:
        logger.warning("Failed to resolve attachments: %s", error_text(exc))
        blocks = []

    state["resolved_attachment_blocks"] = blocks
    return blocks


def inject_attachment_blocks(messages: list, attachment_blocks: list) -> None:
    """Mutate the last HumanMessage in *messages* to include attachment blocks.

    Handles both plain-text content (string) and already-multimodal content
    (list of dicts).  No-ops when *attachment_blocks* is empty or the last
    message is not a HumanMessage.
    """
    if not attachment_blocks or not messages:
        return

    from langchain_core.messages import HumanMessage

    last = messages[-1]
    if not isinstance(last, HumanMessage):
        return

    if isinstance(last.content, list):
        last.content.append(
            {"type": "text", "text": "\n\nAttached files from the user:\n"}
        )
        last.content.extend(attachment_blocks)
    else:
        text = last.content if isinstance(last.content, str) else str(last.content)
        messages[-1] = HumanMessage(content=build_multimodal_content(text, attachment_blocks))


def build_multimodal_content(
    text: str,
    attachment_blocks: list[dict[str, Any]] | None,
) -> list[dict[str, Any]] | str:
    """Build multimodal content for a ``HumanMessage``.

    When *attachment_blocks* is non-empty the function returns a content
    list suitable for ``HumanMessage(content=<list>)``.  The attachment
    blocks are appended after the text so the model sees the query first
    and the images immediately after.

    When *attachment_blocks* is empty or ``None`` the original *text* string
    is returned unchanged, preserving existing behaviour for non-attachment
    requests.
    """
    if not attachment_blocks:
        return text

    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    content.append({"type": "text", "text": "\n\nAttached files from the user:\n"})
    content.extend(attachment_blocks)
    return content
