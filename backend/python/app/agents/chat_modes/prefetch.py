"""`prefetch_retrieval()`: upfront internal-knowledge search for
`internal_search` mode, run BEFORE the agent's first turn so a simple
query answers in one turn with zero tool calls (today's chatbot latency
profile) instead of paying a full ReAct round-trip (model call -> tool
call -> model call) just to fetch the same context the model could have
been handed immediately.

Builds and renders its context through the same `KnowledgeContextBuilder`
and `KnowledgeRenderer` the search tool uses, so a prefetched context block
and a follow-up search result look alike to the model, and citation ref
numbering stays on one `CitationRefMapper` across both.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.configuration_service import ConfigStoreUnavailable
from app.exceptions.fastapi_responses import Status
from app.modules.agents.privacy.ledger import NOOP_LEDGER, bind_ledger
from app.modules.retrieval import degraded_notice
from app.modules.retrieval.context.builder import KnowledgeContextBuilder
from app.modules.retrieval.context.hit_choice import choice_note, hit_records
from app.modules.retrieval.context.ordering import relevance_ordered_context
from app.modules.retrieval.context.renderer import render_knowledge
from app.modules.retrieval.context.targeted import (
    cap_passages_per_record,
    more_passages_list,
    more_passages_note,
    passages_per_record,
    search_max_chars,
    targeted_retrieval_enabled,
)
from app.modules.retrieval.context.units import unit_children
from app.modules.retrieval.retrieved_review import (
    REVIEW_STRICT_STATE_KEY,
    RetrievedResults,
    ReviewAdmission,
    keep_items,
    merge_requeried,
    record_id_of,
    requery_chosen,
    review_call,
    review_clock,
    review_deadline,
    reviewing,
    vrids_of,
    with_cited_docs,
    withheld_by,
)
from app.modules.retrieval.selection_scope import connection_sources_of
from app.utils.chat_helpers import CitationRefMapper, ImageBudget, is_base64_image
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import failure_reason, log_failure

if TYPE_CHECKING:
    import logging
    from collections.abc import Mapping

    from app.modules.retrieval.context.hit_choice import HitChoice
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.utils.chat_helpers import AdmitIds
    from app.utils.image_admission import ImageAdmission

__all__ = [
    "PREFETCHED_CONTEXT",
    "PrefetchResult",
    "filter_notice_constraint",
    "prefetch_retrieval",
    "review_notice_constraint",
    "search_failure_constraint",
    "search_incomplete_constraint",
]

# Statuses `RetrievalService.search_with_filters()` uses for "the backend
# itself failed/is unavailable" -- as opposed to "ran fine, found nothing"
# (which returns 200 with empty `searchResults`, handled as `is_empty`
# below, not an error). Mirrors the check `_generate_internal_search_
# stream()` ran on the same call.
_RETRIEVAL_ERROR_STATUS_CODES = frozenset({202, 404, 500, 503})
# The request's own filter was refused (an entity filter too broad for what the
# user can read, or unusable): not "nothing found", and the user has to be told.
_FILTER_REFUSED_STATUS_CODE = 422
# Of the error statuses, the ones where the search itself could not run. The
# rest (nothing indexed yet, nothing this user can read) are answers.
_SEARCH_FAILED_STATUSES = frozenset({
    Status.ERROR.value,
    Status.SEARCH_INDEX_UNAVAILABLE.value,
    Status.EMBEDDING_OUT_OF_CREDIT.value,
    Status.EMBEDDING_RATE_LIMITED.value,
    Status.EMBEDDING_REFUSED.value,
    Status.EMBEDDING_TIMED_OUT.value,
    Status.EMBEDDING_UNAVAILABLE.value,
    Status.PERMISSION_CHECK_UNAVAILABLE.value,
    Status.VECTOR_DB_NOT_READY.value,
    # A record filter that ran out of time: what it found so far is not the answer.
    Status.SEARCH_TIMED_OUT.value,
    # Storage could not read any of the matches.
    Status.STORAGE_UNAVAILABLE.value,
})
# The raised exception's text describes our infrastructure, not the search.
_SEARCH_RAISED_NOTICE = "The search could not run."


@dataclass
class PrefetchResult:
    """Pure data produced by one upfront retrieval call. Never mutates
    caller state -- `chat_modes/setup.py` is solely responsible for
    applying this onto `AgentContext.tool_state`."""

    formatted_context: str
    final_results: list[dict[str, Any]]
    virtual_record_id_to_result: dict[str, Any]
    tool_records: list[dict[str, Any]]
    citation_ref_mapper: CitationRefMapper
    is_empty: bool
    error_message: str | None = field(default=None)
    # IMAGE blocks captured during formatting (`collected_images` side-
    # channel — see `chat_helpers.build_message_content_array`). `chat_modes/setup.py`
    # merges these into `context.attachment_image_blocks` so the existing
    # `shape_image_injection` PRE_MODEL hook delivers them to the model,
    # since prefetch produces plain text (folded into `goal.constraints`),
    # not a tool result that could carry a multipart `ToolMessage`.
    collected_images: list[dict[str, Any]] = field(default_factory=list)
    # `final_results` most relevant first; `final_results` itself is in
    # reading order.
    ranked_results: list[dict[str, Any]] = field(default_factory=list)
    # Why the request's filter could not be applied; the answer must say so.
    filter_notice: str | None = field(default=None)
    # Why the search failed outright, so the model does not read its empty
    # context as "nothing matched". None for a search that ran.
    failure_notice: str | None = field(default=None)
    # The search ran, but part of the index did not answer.
    incomplete_notice: str | None = field(default=None)
    # Why what the review chose is not all of the context (a chosen record's passages could not be added, or the
    # whole result was dropped); the answer must say so.
    review_notice: str | None = field(default=None)
    # What a choice among the matches says of itself (``HitChoice.note``).
    chosen_note: str = field(default="")


def _is_followup(previous_conversations: list[dict[str, Any]] | None) -> bool:
    """Identical signal `chatbot.py` used (`len(previousConversations) > 0`)
    -- not a smarter heuristic, deliberately, so prefetch skip/run behavior
    doesn't silently diverge from what shipped before this migration."""
    return bool(previous_conversations)


async def prefetch_retrieval(
    *,
    query: str,
    org_id: str,
    user_id: str,
    retrieval_service: Any,
    graph_provider: "IGraphDBProvider",
    blob_store: "BlobStorage",
    filters: dict[str, Any] | None,
    limit: int | None,
    is_multimodal_llm: bool,
    previous_conversations: list[dict[str, Any]] | None,
    logger: "logging.Logger",
    force: bool = False,
    ref_mapper: CitationRefMapper | None = None,
    image_budget: ImageBudget | None = None,
    image_admission: ImageAdmission | None = None,
    caller_user_id: str | None = None,
    read_in_full: bool = False,
    can_fetch: bool = True,
    time_range: dict[str, int] | None = None,
    code_vector_scope: str | None = None,
    review_context: Mapping[str, Any] | None = None,
    admit_ids: "AdmitIds | None" = None,
    choice: "HitChoice | None" = None,
) -> PrefetchResult | None:
    """Runs upfront retrieval for the current query.

    Returns `None` when prefetch should be skipped -- a detected follow-up
    turn (the raw follow-up utterance, e.g. "what about last week?", is a
    poor standalone retrieval query; the registered `search_internal_
    knowledge` tool stays available for the agent to issue a proper
    follow-up search itself). `force=True` (Ollama/no-tool-calls
    degradation) always runs prefetch regardless of follow-up detection,
    since there is no tool for the agent to fall back on in that case.

    `ref_mapper`, when given, is the SAME `CitationRefMapper` the caller
    already handed to the request's dynamic tools (e.g. `fetch_url`/
    `web_search` via `tool_loader.py`) -- reusing it here (rather than the
    default fresh one) keeps every citation on this request numbered
    through one mapper, so a mapper swap after prefetch resolves doesn't
    orphan refs those tools already registered. See `chat_modes/setup.py`'s
    `_produce()` for the call site this matters for.

    `review_context`, when given, is the request's chat state: the search's results are reviewed
    (`modules/retrieval/retrieved_review`) before anything is built from them, so the context, the record map and the
    tool records hold only the records the review keeps.

    `image_admission`, when given, is the request's arbiter: images prefetch
    attaches count against the model's cap, and a later search sees them as
    already sent.

    Under TARGETED_RETRIEVAL the context names records that had more matching
    passages and how to read them. `read_in_full` (THOROUGH_RETRIEVAL's
    full-read policy, where the fetch tool takes no `query`) asks for a whole
    read instead; `can_fetch=False` (a turn with no tools) leaves the note out.

    `time_range` is the turn's dates (``turn_filters``). The prefetch searches inside them and runs no search
    without them: whatever ``strictDates`` says, nothing from outside a turn's dates is added to its context.

    `admit_ids` is the turn's people scope: the graph context added to the hits names only records it admits.
    `choice`, when the chat extension makes one, says which of the hits are shown (``HitChoice``).
    """
    if not force and _is_followup(previous_conversations):
        return None

    ref_mapper = ref_mapper if ref_mapper is not None else CitationRefMapper()
    review_admissions: list[Any] | None = (
        [] if review_context is not None and reviewing(review_context) else None
    )
    sink = {} if review_admissions is None else {"admission_sink": review_admissions}
    try:
        result = await retrieval_service.search_with_filters(
            queries=[query],
            org_id=org_id,
            user_id=user_id,
            limit=limit,
            filter_groups=filters,
            time_range=time_range,
            caller_user_id=caller_user_id,
            # Only when set, so a turn without the option makes the call it always made.
            **({"code_vector_scope": code_vector_scope} if code_vector_scope else {}),
            **sink,
            evidence_for=query,
        )
        # The search's results are known now: their review answers by this moment plus its budget.
        known_at = review_clock()
    except (ConfigStoreUnavailable, SecretUnavailable):
        # The settings the search needs cannot be reached or read: the turn fails now (503), instead of answering
        # without the knowledge it was asked to search, or retrying a search that cannot run.
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced as a graceful empty prefetch
        # The turn carries on without it. No error text: a search error can quote the query.
        log_failure(logger, "prefetch.failed", exc, include_error_text=False)
        return PrefetchResult(
            formatted_context="",
            final_results=[],
            virtual_record_id_to_result={},
            tool_records=[],
            citation_ref_mapper=ref_mapper,
            is_empty=True,
            error_message=failure_reason(exc),
            failure_notice=_SEARCH_RAISED_NOTICE,
        )

    status_code = result.get("status_code", 500)
    if status_code == _FILTER_REFUSED_STATUS_CODE:
        message = result.get("message") or "The filter could not be applied."
        return PrefetchResult(
            formatted_context="",
            final_results=[],
            virtual_record_id_to_result={},
            tool_records=[],
            citation_ref_mapper=ref_mapper,
            is_empty=True,
            error_message=message,
            filter_notice=message,
        )
    if status_code in _RETRIEVAL_ERROR_STATUS_CODES:
        message = result.get("message", "Search failed")
        return PrefetchResult(
            formatted_context="",
            final_results=[],
            virtual_record_id_to_result={},
            tool_records=[],
            citation_ref_mapper=ref_mapper,
            is_empty=True,
            error_message=message,
            failure_notice=(
                message if result.get("status") in _SEARCH_FAILED_STATUSES
                else result.get("searchIncomplete") or None
            ),
        )

    incomplete_notice = result.get("searchIncomplete") or None
    search_results = result.get("searchResults", [])
    virtual_to_record_map = result.get("virtual_to_record_map", {})
    review_notice: str | None = None
    not_kept: set[str] = set()
    # A strict request reviews an empty search too, so a review that cannot run is told, not read as nothing found.
    if review_admissions is not None and review_context is not None and (
        search_results or review_context.get(REVIEW_STRICT_STATE_KEY)
    ):
        call_id = uuid.uuid4().hex
        cited = {vrid: rid for vrid, record in virtual_to_record_map.items() if (rid := record_id_of(record))}
        review = await review_call(
            review_context, call_id,
            RetrievedResults(
                ranked=vrids_of(search_results), admission=ReviewAdmission(review_admissions, cited), cited=cited,
            ),
            review_deadline(review_context, known_at),
            records=virtual_to_record_map,
        )
        if review.dropped:
            return PrefetchResult(
                formatted_context="",
                final_results=[],
                virtual_record_id_to_result={},
                tool_records=[],
                citation_ref_mapper=ref_mapper,
                is_empty=True,
                review_notice=review.notice,
            )
        if review.keep is not None or review.cite_docs or review.requery_vrids:

            async def _requery(vrids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
                again = await retrieval_service.search_with_filters(
                    queries=[query], org_id=org_id, user_id=user_id, limit=limit, filter_groups=filters,
                    caller_user_id=caller_user_id, virtual_record_ids_from_tool=vrids, time_range=time_range,
                    **({"code_vector_scope": code_vector_scope} if code_vector_scope else {}), **sink,
                )
                if again.get("status_code", 200) in _RETRIEVAL_ERROR_STATUS_CODES | {_FILTER_REFUSED_STATUS_CODE}:
                    raise RuntimeError("the narrowed search failed")
                return again.get("searchResults", []), again.get("virtual_to_record_map", {})

            again = await requery_chosen(review_context, call_id, review, _requery, narrowing=None)
            # A dropped hit the second review accepted is shown after all; one it rejected is withheld too.
            not_kept = set(withheld_by(review, vrids_of(search_results), again))
            search_results, virtual_to_record_map = merge_requeried(
                keep_items(review, search_results), with_cited_docs(review, virtual_to_record_map), again,
            )
            review_notice = again.notice
    # After the review: what the review kept or re-searched passes the choice like any match.
    if choice is not None:
        search_results = await choice.matches(search_results, hit_records(virtual_to_record_map))

    knowledge = await KnowledgeContextBuilder(
        blob_store=blob_store,
        graph_provider=graph_provider,
        org_id=org_id,
        user_id=user_id,
        config_service=getattr(blob_store, "config_service", None),
        connection_sources=connection_sources_of(filters),
        admit_ids=admit_ids,
        choice=choice,
    ).build(
        search_results,
        virtual_to_record_map,
        is_multimodal_llm=is_multimodal_llm,
        include_fk_children=True,
        # A table the review left out must not come back as one a kept table names by its keys.
        withheld=not_kept,
        evidence=result.get("evidencePlan"),
    )
    virtual_record_id_to_result = {
        vrid: record for vrid, record in knowledge.virtual_record_id_to_result.items() if vrid not in not_kept
    } if not_kept else knowledge.virtual_record_id_to_result
    if knowledge.storage_incomplete and not incomplete_notice:
        # A record of the page could not be read for the answer: the model is told, as for a partial page.
        incomplete_notice = degraded_notice.STORAGE_INCOMPLETE_MESSAGE
    if not knowledge.ranked:
        return PrefetchResult(
            formatted_context="",
            final_results=[],
            virtual_record_id_to_result=virtual_record_id_to_result,
            tool_records=[],
            citation_ref_mapper=ref_mapper,
            is_empty=True,
            # Nothing found in the part that answered is no finding at all.
            failure_notice=incomplete_notice,
            review_notice=review_notice,
            chosen_note=choice_note(choice),
        )

    # TARGETED_RETRIEVAL: the first-turn context is held to what one search
    # result may hold, a few passages per record, like the search tool's.
    # A Private mode's evidence cut has already sized the passages to its
    # token budget: trimming one it admitted drops text it paid for (a form's
    # cells that sit far from the matched one). A selection with no token cut
    # (gpu_large) keeps these limits.
    token_cut = knowledge.selection is not None and knowledge.selection.evidence_tokens is not None
    targeted = targeted_retrieval_enabled() and not token_cut
    per_record = passages_per_record(limit) if targeted else 0
    omitted: dict[str, int] = {}
    if targeted:
        capped = cap_passages_per_record(knowledge.ranked, per_record)
        knowledge.ranked = capped.units
        omitted = capped.omitted

    max_chars: int | None = None
    if targeted:
        max_chars = (
            _room_for_records(omitted, per_record, virtual_record_id_to_result, focused_reads=not read_in_full)
            if can_fetch else search_max_chars()
        )

    if image_admission is not None and is_multimodal_llm:
        await image_admission.warm([
            content
            for unit in knowledge.ranked
            for item in (unit, *unit_children(unit))
            if is_base64_image(content := item.get("content"))
        ])
    # Nothing is shown yet, and a Private mode shows only some of the passages: whoever gives this to the model writes down
    # what it gives (`setup.apply_prefetch`).
    with bind_ledger(NOOP_LEDGER):
        rendered = render_knowledge(
            knowledge.ranked,
            virtual_record_id_to_result,
            ref_mapper=ref_mapper,
            is_multimodal_llm=is_multimodal_llm,
            by_relevance=relevance_ordered_context(),
            image_budget=image_budget if image_budget is not None else ImageBudget(),
            image_admission=image_admission,
            max_chars=max_chars,
        )
    flat_parts = [item for sublist in rendered.parts for item in sublist]
    formatted_context = "\n".join(
        part["text"] for part in flat_parts if part.get("type") == "text" and part.get("text")
    )
    if targeted and can_fetch and formatted_context.strip():
        shown = {unit.get("virtual_record_id") for unit in rendered.units}
        shown_omitted = {vrid: count for vrid, count in omitted.items() if vrid in shown}
        more = more_passages_list(shown_omitted, virtual_record_id_to_result, focused_reads=not read_in_full)
        if more:
            formatted_context = (
                more_passages_note(per_record, len(shown_omitted), 0, focused_reads=not read_in_full)
                + formatted_context + more
            )

    return PrefetchResult(
        formatted_context=formatted_context,
        final_results=rendered.units,
        virtual_record_id_to_result=virtual_record_id_to_result,
        tool_records=list(virtual_record_id_to_result.values()),
        citation_ref_mapper=ref_mapper,
        is_empty=not formatted_context.strip(),
        collected_images=rendered.images,
        ranked_results=rendered.ranked,
        incomplete_notice=incomplete_notice,
        failure_notice=None if formatted_context.strip() else incomplete_notice,
        review_notice=review_notice,
        chosen_note=choice_note(choice),
    )


def _room_for_records(
    omitted: dict[str, int], per_record: int, records: dict[str, Any], *, focused_reads: bool,
) -> int:
    """What the records may take of a targeted first-turn context: the
    search result's size less the note and list about trimmed records, sized
    as if every trimmed record were shown, which the real ones never exceed."""
    suffix = more_passages_note(per_record, len(omitted), 0, focused_reads=focused_reads) + (
        more_passages_list(omitted, records, focused_reads=focused_reads)
    )
    return max(search_max_chars() - len(suffix), 0)


# How the goal's note with an upfront search's passages starts; their records are in the tool state.
PREFETCHED_CONTEXT = "Relevant internal knowledge base context retrieved for this query "


def filter_notice_constraint(notice: str) -> str:
    """What the model is told when the request's filter was refused."""
    return (
        f"The filter on this question could not be applied: {notice} Tell the user this, "
        "and how to narrow the filter. Do not answer as if no documents matched."
    )


def review_notice_constraint(notice: str) -> str:
    """What the model is told when a record the person chose could not be fully loaded."""
    return f"{notice} Tell the user this. Do not answer as if that document had been read in full."


def search_failure_constraint(notice: str, *, can_search: bool) -> str:
    """What the model is told when the search run before its first turn failed."""
    then = (
        "Search again with the search tool. If that fails too, tell the user the "
        "knowledge base could not be searched just now."
        if can_search
        else "Tell the user the knowledge base could not be searched just now."
    )
    return (
        f"The knowledge base search run for this question did not complete: {notice} "
        f"Its empty result does not show that nothing matches. {then} "
        "Do not answer as if no documents matched."
    )


def search_incomplete_constraint(notice: str, *, can_search: bool) -> str:
    """Leads the prefetched context when part of the index did not answer."""
    then = (
        "search again before saying it does not."
        if can_search
        else "do not say it does not exist."
    )
    return f"Note: {notice} A document missing from the context below may still exist; {then}\n\n"
