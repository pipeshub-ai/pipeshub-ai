"""Read part of a record, or a whole Slack or mail thread, within a character budget.

The connector service's `GET /api/v1/records/{record_id}/content` returns a
record whole, which a long document or a pull request with its diffs makes
larger than any caller's tool-output limit. This route serves the same record
through the assistant's budgeted reader, which needs the search index to rank
a record's blocks against a question -- and the index lives in this service.
The API gateway sends a record-content request here when it asks for part of a
record (`query`, `startBlock`, `maxChars`) or a thread (`mode=thread`), and to
the connector service otherwise, so existing callers see no change.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request

from app.api.connection_limit import ids_outside_connection, refuse_outside_connection
from app.api.middlewares.auth import connection_limit, require_scopes
from app.api.scope_family import READ, refuse_node_outside_family
from app.config.constants.arangodb import CollectionNames
from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import OAuthScopes
from app.core.org_context import current_org_id
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.authz.chat_content_access import can_read_record, is_chat_content
from app.modules.demo_data.access import refuse_hidden_demo_record
from app.modules.pipeline.parse_now import ParseNow, optional_redis
from app.modules.retrieval.selection_scope import within_connection
from app.services.model_identity.boundary import principal_from_request_user
from app.services.model_identity.runtime import call_scope
from app.services.model_identity.workload import Workload
from app.utils.chat_helpers import accessible_node_ids, get_enhanced_metadata
from app.utils.error_class import error_text, log_failure
from app.utils.fetch_full_record import _fetch_multiple_records_impl
from app.utils.fetch_slack_thread import (
    _fetch_thread_records_impl,
    _resolve_slack_channel_record,
    _resolve_thread_record_group,
)
from app.utils.mail_thread import MAX_THREAD_MAILS, mail_thread
from app.utils.not_indexed import not_indexed_note
from app.utils.record_extract import extract_record
from app.utils.record_reader import (
    DEFAULT_READ_CHARS,
    MAX_READ_CHARS,
    MIN_READ_CHARS,
    read_record,
    read_thread,
)
from app.utils.user_lookup import (
    get_document_or_503,
    read_or_503,
    refuse_failed_record_read,
)
from app.utils.user_messages import DATABASE_UNREACHABLE

if TYPE_CHECKING:
    from app.containers.query import QueryAppContainer

router = APIRouter()

# A question longer than this is not a question about one record.
_MAX_QUERY_CHARS = 2_000

# Mails of a thread loaded for one read: each costs a content download, and few reads have room for more.
_MAIL_THREAD_PAGE = 25


async def _check_access(request: Request, graph_provider: Any, record_id: str) -> set[str]:  # noqa: ANN401
    """The same gate as the connector service's content route: a record the caller
    can't open, and a switched-off demo record, get the 404 an id that names no
    record gets, so a refusal never says whether the record exists. Returns the
    accessible ids, for the fetch to reuse."""
    container: QueryAppContainer = request.app.container
    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")
    try:
        doc = await get_document_or_503(graph_provider, record_id, CollectionNames.RECORDS.value)
        if is_chat_content(doc):
            # The installed chat access may open a file the graph alone does not, as on the content route.
            granted = await read_or_503(can_read_record(graph_provider, user_id=user_id, org_id=org_id, record=doc))
            accessible = {record_id} if granted else set[str]()
        else:
            accessible = await accessible_node_ids(graph_provider, {record_id}, user_id, org_id, opening=True)
        if record_id not in accessible:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")
        await refuse_hidden_demo_record(
            graph_provider, container.config_service(), org_id, user_id, (doc or {}).get("connectorId"),
        )
        await refuse_outside_connection(request, graph_provider, org_id, user_id, record_id)
        # connector:read admits these routes; a collection's file also needs kb:read.
        await refuse_node_outside_family(request.state.user, graph_provider, record_id, READ)
        return accessible
    except HTTPException:
        raise
    except PermissionVerificationUnavailableError as exc:  # the access check could not be made: the record routes' 503
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=DATABASE_UNREACHABLE, headers={"Retry-After": "5"},
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to check record access",
        ) from exc


async def _fetch_mail_thread(
    request: Request, graph_provider: Any, blob_store: Any, record_id: str, start_record: int,  # noqa: ANN401
) -> dict[str, Any] | None:
    """The mails of this one's thread that the caller may open, oldest first, as `_fetch_thread_records_impl` answers
    for Slack; None for a record in no mail thread. Only a page of them from `start_record` on is loaded: it ends at
    `loaded_to`, and a mail outside it or that could not be loaded is None."""
    user_id = request.state.user.get("userId")
    org_id = current_org_id()

    async def inside_connection(ids: list[str]) -> set[str]:
        return set(ids) - await ids_outside_connection(request, graph_provider, org_id, user_id, ids)

    mails = await mail_thread(graph_provider, record_id, org_id, user_id, within=inside_connection)
    ids = [mail.id for mail in mails]
    if not ids:
        return None
    page = ids[start_record:start_record + _MAIL_THREAD_PAGE]
    result = await _fetch_multiple_records_impl(
        record_ids=page,
        virtual_record_id_to_result={},
        graph_provider=graph_provider,
        blob_store=blob_store,
        org_id=org_id,
        user_id=user_id,
        connection_sources=connection_limit(request.state.user),
        accessible=set(page),
    )
    read = {record["id"]: record for record in result.get("records") or []}
    return {
        "ok": True,
        "records": [read.get(i) for i in ids],
        "skipped_record_ids": [i for i in page if i not in read],
        "loaded_to": start_record + len(page),
    }


@router.get(
    "/records/{record_id}/read",
    dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))],
)
async def read_record_content(
    record_id: str,
    request: Request,
    *,
    mode: Literal["record", "thread"] = Query(
        "record",
        description=(
            "`record` reads this record; `thread` reads the whole Slack or email thread it belongs to. "
            "A Slack record in no single thread (several channel messages, or a message "
            "without replies) reads as itself, then the threads its messages started."
        ),
    ),
    query: str | None = Query(
        None, max_length=_MAX_QUERY_CHARS,
        description=(
            "What the caller is looking for. A record too large for `max_chars` then shows "
            "the blocks most relevant to it first. Ignored when `start_block` is given."
        ),
    ),
    start_block: int | None = Query(
        None, ge=0,
        description=(
            "Read in order from this block (the `nextStartBlock` of a previous read). "
            "In thread mode it applies to the record at `start_record`."
        ),
    ),
    start_record: int = Query(
        0, ge=0, description="Thread mode: start at this record (the `nextStartRecord` of a previous read).",
    ),
    max_chars: int = Query(
        DEFAULT_READ_CHARS, ge=MIN_READ_CHARS, le=MAX_READ_CHARS,
        description="Most characters of content to return.",
    ),
    extract: bool = Query(
        False,
        description=(
            "Record mode, with `query`: return only the passages that answer `query`, copied "
            "word for word by the model assigned to the `reader` role (else the default "
            "model), and the tokens that call used. Falls back to the plain read when the "
            "model cannot be reached."
        ),
    ),
) -> dict[str, Any]:
    container: QueryAppContainer = request.app.container
    logger = container.logger()
    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")
    graph_provider = await container.graph_provider()

    if extract and (mode != "record" or not (query and query.strip()) or start_block is not None):
        raise HTTPException(
            status_code=HttpStatusCode.UNPROCESSABLE_ENTITY.value,
            detail="`extract` reads one record for a `query`: send it with `query`, without `start_block` or thread mode.",
        )

    accessible = await _check_access(request, graph_provider, record_id)
    blob_store = await container.blob_store()

    if mode == "thread":
        # Told apart before reading, so "not from Slack" is the caller's 422
        # rather than a failure of ours -- and a graph read that failed is a
        # 500 (a 503 when the graph could not answer: the request log's
        # hand-over), not a claim that the record has no thread. Any Slack
        # record reads: one in no single thread comes back as itself, followed
        # by the threads its messages started.
        try:
            thread_group = await _resolve_thread_record_group(
                record_id, graph_provider, raise_on_error=True,
            )
            channel_record = None if thread_group else await _resolve_slack_channel_record(
                record_id, graph_provider, raise_on_error=True,
            )
            mails = None if thread_group or channel_record else await _fetch_mail_thread(
                request, graph_provider, blob_store, record_id, start_record,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Error resolving the thread of %s: %s", record_id, error_text(exc), exc_info=True)
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Failed to read the thread",
            ) from exc
        if not thread_group and not channel_record and mails is None:
            raise HTTPException(
                status_code=HttpStatusCode.UNPROCESSABLE_ENTITY.value,
                detail=(
                    "This record is not part of a Slack or email thread that can be read: thread mode reads "
                    f"Slack records, and mails in a thread of up to {MAX_THREAD_MAILS}. Read this record without "
                    "thread mode."
                ),
            )
        limit = connection_limit(request.state.user)
        try:
            result = mails or await _fetch_thread_records_impl(
                record_id=record_id,
                virtual_record_id_to_result={},
                graph_provider=graph_provider,
                blob_store=blob_store,
                org_id=org_id,
                config_service=container.config_service(),
                user_id=user_id,
                # Bounds the replies, and so the note, thread summaries and skipped ids.
                scope_state=None if limit is None else {"filters": within_connection({}, limit)},
            )
        except Exception as exc:
            logger.error("Error reading the thread of %s: %s", record_id, error_text(exc), exc_info=True)
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Failed to read the thread",
            ) from exc
        if not result.get("ok"):
            logger.error("Thread read failed for %s: %s", record_id, result.get("error"))
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Failed to read the thread",
            )
        records = result.get("records") or []
        # A record in no single thread says what it holds: which of its
        # messages started threads, or that none has replies. Said once, at
        # the start, inside the caller's budget.
        note = result.get("note")
        first_page = start_record == 0 and not start_block
        lead = f"[{note}]\n\n" if note and first_page else ""
        response = await read_thread(
            records,
            max_chars=max_chars - len(lead),
            start_record=start_record,
            start_block=start_block or 0,
            loaded_to=result.get("loaded_to"),
        )
        if lead:
            response["content"] = lead + response["content"]
            response["chars"] = len(response["content"])
        response["maxChars"] = max_chars
        if "threads" in result:
            response["threads"] = [
                {
                    "threadRecordGroupId": t.get("thread_record_group_id"),
                    "recordCount": t.get("record_count"),
                }
                for t in result.get("threads") or []
            ]
            response["threadsNotRead"] = result.get("threads_not_read") or 0
        # Replies the caller may see but whose content could not be loaded:
        # named, so a gap in the conversation is not read as silence.
        response["unreadableRecordIds"] = result.get("skipped_record_ids") or []
        return response

    try:
        result = await _fetch_multiple_records_impl(
            record_ids=[record_id],
            virtual_record_id_to_result={},
            graph_provider=graph_provider,
            blob_store=blob_store,
            org_id=org_id,
            user_id=user_id,
            connection_sources=connection_limit(request.state.user),
            accessible=accessible,
            # A later page reads what the first left stored; it never starts a parse.
            parse_now=None if start_block else ParseNow(
                container.config_service(), logger, redis_provider=await optional_redis(container.config_service(), logger),
            ),
        )
    except Exception as exc:
        logger.error("Error fetching record content for %s: %s", record_id, error_text(exc), exc_info=True)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to fetch record content",
        ) from exc
    refuse_failed_record_read(result, record_id)

    if not result.get("ok") or not result.get("records"):
        # Past the access check, so a record without indexed content is
        # described rather than reported as missing.
        unindexed = (result.get("not_indexed_records") or {}).get(record_id)
        content = (
            f"{unindexed['context']}\n\n{not_indexed_note(unindexed['status'], preparing=unindexed.get('preparing'), waited=unindexed.get('waited'))}"
            if unindexed else "No record found"
        )
        body = {"content": content, "mode": "record", "recordId": record_id, "complete": True,
                "nextStartBlock": None, "chars": len(content), "maxChars": max_chars}
        # `complete` stays true: the note is the whole answer for now, and no later block is waiting.
        return {**body, "preparing": True} if unindexed and unindexed.get("preparing") == "waiting" else body

    retrieval_service = None
    if query and query.strip() and start_block is None:
        retrieval_service = await container.retrieval_service()
    if extract and query:
        try:
            # The reader model runs for this user, on their identity and budget, as a search does.
            async with call_scope(
                principal_from_request_user(request.state.user),
                Workload.SEARCH,
                config_service=container.config_service(),
                container=container,
            ):
                return await extract_record(
                    result["records"][0],
                    query=query.strip(),
                    config_service=container.config_service(),
                    retrieval_service=retrieval_service,
                    user_id=user_id,
                    org_id=org_id,
                    logger=logger,
                    fallback_chars=max_chars,
                )
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Error extracting from record %s: %s", record_id, error_text(exc), exc_info=True)
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Failed to format record content",
            ) from exc
    try:
        return await read_record(
            result["records"][0],
            max_chars=max_chars,
            start_block=start_block,
            query=query,
            retrieval_service=retrieval_service,
            user_id=user_id,
            org_id=org_id,
        )
    except Exception as exc:
        logger.error("Error formatting record content for %s: %s", record_id, error_text(exc), exc_info=True)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to format record content",
        ) from exc


# A block index is a signed 32-bit integer wherever it is stored or linked.
MAX_BLOCK_INDEX = 2**31 - 1

# What a block's position says, as a citation's metadata names it, and the name the route answers with.
_POSITION_FIELDS = {
    "pageNum": "pageNum", "blockNum": "blockNum", "bounding_box": "boundingBox",
    "sheetName": "sheetName", "sheetNum": "sheetNum", "slideNumber": "slideNumber", "blockText": "text",
}


@router.get(
    "/records/{record_id}/blocks/{block_index}",
    dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))],
)
async def get_block_position(
    record_id: str,
    request: Request,
    block_index: int = Path(..., ge=0, le=MAX_BLOCK_INDEX),
) -> dict[str, Any]:
    """Where a block sits in its record's file: page, slide, sheet and row, box, and its text.

    A citation link (`/record/{id}/preview#blockIndex=N`) carries only the block's index, so the
    record page asks this to open the preview at the block. Behind the read route's gate: a record
    the caller can't open is the 404 a missing one gets.
    """
    container: QueryAppContainer = request.app.container
    logger = container.logger()
    graph_provider = await container.graph_provider()
    accessible = await _check_access(request, graph_provider, record_id)
    try:
        result = await _fetch_multiple_records_impl(
            record_ids=[record_id],
            virtual_record_id_to_result={},
            graph_provider=graph_provider,
            blob_store=await container.blob_store(),
            org_id=current_org_id(),
            user_id=request.state.user.get("userId"),
            connection_sources=connection_limit(request.state.user),
            accessible=accessible,
            parse_now=None,
        )
        records = (result.get("records") or []) if result.get("ok") else []
        blocks = ((records[0].get("block_containers") or {}).get("blocks") or []) if records else []
        meta = get_enhanced_metadata(records[0], blocks[block_index], {}) if block_index < len(blocks) else None
    except Exception as exc:
        log_failure(logger, "record_block.read", exc, include_error_text=False, record_id=record_id, block_index=block_index)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to read the block",
        ) from exc
    if meta is None:
        # A store failure is the retryable 503 (the reader logged it where it failed). Otherwise the refusal's own
        # answer: an out-of-range link and a record the caller can't open look alike.
        refuse_failed_record_read(result, record_id)
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")
    position = {out: meta[key] for key, out in _POSITION_FIELDS.items() if meta.get(key) not in (None, "", [None])}
    return {"recordId": record_id, "blockIndex": block_index, **position}
