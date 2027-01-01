"""Knowledge graph search operation.

Extracted from Retrieval.search_internal_knowledge so it can be called by
knowledgegraph__search while the old retrieval__search_internal_knowledge
shim (kept during transition) delegates here too.

The parameter rename from ``connector_ids`` → ``source_ids`` is the only
LLM-visible change; the resolution logic is identical.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.core.exceptions import RunAborted
from app.agent_loop_lib.hooks.middleware.builtin.budget_reduction import (
    DEFAULT_MAX_RESULT_CHARS,
)
from app.agents.actions.knowledge_graph.ops import INVALID_CALL
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    ENTITY_ID_FILTER_KEY_CACHE_KEY,
    RECORD_SCOPED_ENTITY_CACHE_KEY,
    load_entity_access_context,
    merge_filter_groups,
    remember_trail_groups,
)
from app.agents.actions.knowledge_graph.ops.entity_records import (
    resolve_entity_virtual_ids,
)
from app.agents.actions.knowledge_graph.ops.fetch import FETCH_RECORD_TOOL_NAME
from app.agents.actions.knowledge_graph.ops.index_pending import (
    pending_lines,
    pending_records,
    targeted_records,
    with_pending,
)
from app.agents.actions.knowledge_graph.ops.outside_dates import (
    OUTSIDE_DATES_SEARCH_LIMIT,
    OutsideDatesRecord,
    outside_dates_for_model,
    outside_dates_pointer,
    pick_outside_dates,
    quietly,
    shown_ids,
    wants_outside_dates,
)
from app.agents.actions.knowledge_graph.ops.people_args import with_people_clauses
from app.agents.actions.knowledge_graph.ops.results import (
    compose_result_tail,
    dedupe_append_final_results,
    dedupe_append_tool_records,
    tool_output,
)
from app.agents.actions.knowledge_graph.ops.scope import (
    KnowledgeScope,
    ids_by_turn_filters,
    search_scope,
)
from app.agents.actions.knowledge_graph.ops.search_budget import (
    response_format_error,
    run_response_format,
    search_budget,
)
from app.agents.agent_loop.answer_rules import READ_RECORDS_IN_FULL_STATE_KEY
from app.agents.agent_loop.protocol.run_usage import grep_generation_usage_reporter
from app.config.configuration_service import STORE_FAILURES
from app.connectors.core.base.source_metadata import prepare_shown_fields
from app.core.org_context import spawn_in_request
from app.harness.knowledge.caller import caller_user_id_of
from app.modules.agents.chat_extension import get_chat_extension
from app.modules.agents.privacy.ledger import current_ledger, remember_named
from app.modules.agents.qna.chat_state import (
    remember_record_ids,
    remember_shown_results,
)
from app.modules.retrieval import degraded_notice
from app.modules.retrieval.allowed_scope import ScopeFlights
from app.modules.retrieval.context.builder import KnowledgeContextBuilder
from app.modules.retrieval.context.hit_choice import (
    choice_note,
    hit_records,
    record_id_of,
    within_choice,
)
from app.modules.retrieval.context.ordering import relevance_ordered_context
from app.modules.retrieval.context.ranking import code_first
from app.modules.retrieval.context.renderer import KnowledgeRenderer, Selection
from app.modules.retrieval.context.targeted import (
    PassageCap,
    already_shown,
    cap_passages_per_record,
    more_passages_list,
    more_passages_note,
    remember_shown,
    targeted_retrieval_enabled,
)
from app.modules.retrieval.context.units import unit_children
from app.modules.retrieval.entity_permissions import (
    ACCESS_RESOLVE_CAP_SECONDS,
    RECORD_GROUP_ENTITY_TYPE,
    SEARCH_DEADLINE_SECONDS,
    SEARCH_SCOPE_MAX_ENTITIES,
    EntityAccessError,
)
from app.modules.retrieval.provenance import note_retrieved_by
from app.modules.retrieval.result_merging import (
    CollectionResults,
    ReciprocalRankFusionMerger,
    search_hit_identity,
)
from app.modules.retrieval.retrieved_review import (
    CallReview,
    RetrievedResults,
    ReviewAdmission,
    ReviewDeadline,
    dropped_result,
    keep_items,
    merge_requeried,
    requery_chosen,
    review_call,
    review_deadline,
    reviewing,
    vrids_of,
    with_cited_docs,
    withheld_by,
)
from app.modules.retrieval.retrieved_review import record_id_of as reviewed_record_id_of
from app.modules.retrieval.selection_scope import connection_sources_of
from app.modules.retrieval.title_hits import (
    TitleScope,
    UnindexedMatch,
    find_title_matches,
    render_title_block,
)
from app.modules.retrieval.turn_filters import (
    TURN_TIME_RANGE_STATE_KEY,
    intersect_time_ranges,
    token_user_id_of,
    turn_record_filters,
)
from app.modules.transformers.blob_storage import BlobStorage
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.services.graph_db.interface.graph_db_provider import STRICT_SCOPE_FILTER_KEY
from app.utils.chat_helpers import (
    CitationRefMapper,
    ImageBudget,
    attach_connector_instance_names,
    get_record_id_shortener_if_enabled,
    is_base64_image,
    keep_graph_docs_inside_connection,
    keep_record_text_inside_connection,
    merge_into_records_map,
    note_search_neighbours,
)
from app.utils.error_class import error_text, log_failure
from app.utils.image_admission import admission_from_state
from app.utils.pattern_match import (
    PatternMatchCoverage,
    await_pattern_match,
    cancel_task_if_running,
    grep_hits_on_loaded_records,
    grep_hits_within,
    merge_pattern_match_results,
    pattern_match_wait_budget,
    render_pattern_match_coverage_note,
    render_pattern_match_hint,
    run_pattern_match_with_llm_grep,
    split_hint_entries,
)
from app.utils.record_access import knowledge_user_id_of

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from app.agent_loop_lib.core.messages import Part
    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.agents.record_escalation.models import FetchPlan
    from app.modules.retrieval.context.hit_choice import HitChoice

logger = logging.getLogger(__name__)

_MAX_RETRIEVAL_SOURCES_DIVISOR = 5
# 422: the request's entity filter was refused; its message tells how to narrow it.
_RETRIEVAL_ERROR_STATUS_CODES = frozenset({202, 422, 500, 503})

# Returned when a search limited with source_ids finds nothing.
NARROWED_SEARCH_EMPTY_MESSAGE = (
    "No results in the source(s) you named. Before concluding this does not "
    "exist, search again with source_ids omitted: a source's name rarely says "
    "everything it holds. Skip that only if the user asked to search just "
    "these sources."
)

UNKNOWN_ENTITY_IDS_MESSAGE = (
    "None of the entity_ids {ids} can scope a search in this turn, so nothing was searched. "
    "entity_ids takes the ids knowledgegraph__search_entities returned in this turn, or a record "
    "group this conversation is limited to or knowledgegraph__navigate showed in this turn. To "
    "search one connector or knowledge base, pass its id as source_ids instead; a record id scopes "
    "nothing, so read that record with knowledgegraph__fetch_record. Otherwise call "
    "knowledgegraph__search_entities, or search without entity_ids."
)

# The entity_ids named every record group the conversation is limited to.
SELECTION_IS_THE_SCOPE_NOTE = (
    "Note: the entity_ids are the record groups this conversation is already limited "
    "to, so the whole of them was searched; entity_ids is not needed for them."
)

# A record-group/subcategory scope that stopped at a cap or scan budget.
ENTITY_SCOPE_INCOMPLETE_MESSAGE = (
    "No accessible records turned up among the records checked for the requested "
    "entities, but the check stopped before covering all of them, so this is not "
    "conclusive. Search without entity_ids, or page through the entity with "
    "knowledgegraph__find_records_by_entity."
)

def _fuse_sources(per_source: list[CollectionResults]) -> list[dict[str, Any]]:
    """One ranked list from the per-source searches of a fan-out.

    Each source's scores are rank-fused positions within that search, so they
    do not compare across sources, and appending the lists puts every hit of
    the first source ahead of the next. Fusing the ranks interleaves the
    sources by position, and the fused score replaces each hit's so that
    later ranking by score or by order follows it.
    """
    fused = ReciprocalRankFusionMerger(identity=search_hit_identity).fuse(per_source)
    for hit, score in fused:
        hit["score"] = score
    return [hit for hit, _ in fused]


# The text around the records (fetch plan, header) follows which records are
# shown, so the records are cut again, at most this many times in all, when a
# cut changed it.
_MAX_FIT_PASSES = 3
# Naming grep hits on records the fit dropped may take 1/8 of the result:
# bounded, so dropping more records cannot grow the hint past what they freed.
_DROPPED_GREP_HINT_SHARE = 8
# Records only grep found may take 1/4: the best few with full metadata, the
# rest named on one line. A large store's keyword index returns up to 50, and
# as full blocks sized ahead of the records they displaced the ranked passages.
_GREP_ONLY_HINT_SHARE = 4
_MAX_FULL_GREP_ONLY_HINTS = 10


def _ranked_header(blocks: int, records: int, omitted: int, *, by_relevance: bool, say_how_many: bool = True) -> str:
    order = "most relevant record first; " if by_relevance else ""
    header = (
        f"Top {blocks} block{'s' if blocks != 1 else ''} "
        f"from {records} record{'s' if records != 1 else ''} "
        f"({order}ranked sample — other records may match)."
    )
    if omitted:
        left_out = f"{omitted} lower-ranked record{'s' if omitted != 1 else ''}" if say_how_many else "Lower-ranked records"
        header += f" {left_out} left out to fit the result size."
    return header


@dataclass(frozen=True)
class _ResultFrame:
    """Everything in a search result around the records, for one selection."""

    summary: str
    candidate_suffix: str
    """The fetch candidates, with full record ids (shortened when used)."""
    tail_chars: int
    shown_records: dict[str, Any]
    final_results: list[dict[str, Any]]
    coverage: dict[str, tuple[int, int]]
    plan: FetchPlan

    @property
    def chars(self) -> int:
        return len(self.summary) + self.tail_chars


def _result_frame(
    state: "ChatState",
    selection: Selection,
    records: dict[str, Any],
    pm_shown: list[dict[str, Any]],
    *,
    entity_notes: str,
    pm_hint: str,
    by_relevance: bool,
    preamble: str = "",
    passage_cap: PassageCap | None = None,
    per_record: int = 0,
    block_totals: dict[int, int] | None = None,
    say_how_many: bool = True,
) -> _ResultFrame:
    """The summary, fetch plan and tail a result showing ``selection`` gets.

    Reads the request state and changes nothing in it, so it can be sized for
    more than one selection.

    ``passage_cap`` (``TARGETED_RETRIEVAL``) says which records lost passages
    to the per-record cap; the ones shown are named at the end, with how to
    read the rest, and a line at the top points there.
    """
    from app.modules.agents.record_escalation import (
        analyze_coverage,
        build_candidates,
        render_candidate_table,
        render_coverage_note,
    )

    shown_vrids = {unit.get("virtual_record_id") for unit in selection.ranked}
    shown_vrids.update(entry.get("virtual_record_id") for entry in pm_shown)
    shown_records = {vrid: record for vrid, record in records.items() if vrid in shown_vrids}

    # Coverage over everything accumulated this request, not just this call,
    # so parallel or repeated searches do not each report partial counts.
    final_results = dedupe_append_final_results(state.get("final_results", []), selection.ranked)
    live = state.get("virtual_record_id_to_result")
    full_map = dict(live) if isinstance(live, dict) else {}
    merge_into_records_map(full_map, shown_records)
    coverage = analyze_coverage(final_results, full_map, block_totals)
    seen_rids: set[str] = set()
    records_in_order: list[dict[str, Any]] = []
    for entry in final_results:
        record = full_map.get(entry.get("virtual_record_id") or "")
        rid = record.get("id") if isinstance(record, dict) else None
        if rid and rid not in seen_rids:
            seen_rids.add(rid)
            records_in_order.append(record)
    plan = build_candidates(
        coverage=coverage,
        records_in_relevance_order=records_in_order,
        already_fetched_ids=set(state.get("full_records_fetched", set())),
    )

    candidate_suffix = coverage_note = ""
    if plan.has_candidates:
        needs_whole_doc = bool(state.get("needs_whole_document", False))
        read_in_full = bool(state.get(READ_RECORDS_IN_FULL_STATE_KEY))
        candidate_suffix = render_candidate_table(
            plan, needs_whole_document=needs_whole_doc, read_in_full=read_in_full,
        )
        # At the TOP of the result: the table lands at the bottom, possibly
        # thousands of tokens later, where the model may already be answering.
        coverage_note = render_coverage_note(
            plan, needs_whole_document=needs_whole_doc, read_in_full=read_in_full,
        )
    trim_note = ""
    if passage_cap is not None and selection.ranked:
        shown_omitted = {
            vrid: count for vrid, count in passage_cap.omitted.items() if vrid in shown_records
        }
        # Under the full-read policy the fetch tool takes no `query`.
        focused_reads = not state.get(READ_RECORDS_IN_FULL_STATE_KEY)
        trim_note = more_passages_note(
            per_record, len(shown_omitted), passage_cap.repeats_dropped, focused_reads=focused_reads,
        )
        # Before the candidate table, which closes the result with its own call to action.
        candidate_suffix = more_passages_list(
            shown_omitted, shown_records, focused_reads=focused_reads,
        ) + candidate_suffix
    shown_candidates = candidate_suffix
    if candidate_suffix and selection.record_id_shortener is not None:
        shown_candidates = selection.record_id_shortener.copy().shorten_record_ids_in_text(candidate_suffix)

    if selection.ranked:
        header = _ranked_header(
            len(selection.ranked),
            len({unit.get("virtual_record_id") for unit in selection.ranked}),
            selection.omitted_records,
            by_relevance=by_relevance,
            say_how_many=say_how_many,
        )
        summary = f"{preamble}{header}\n\n{entity_notes}{coverage_note}{trim_note}"
    else:
        n_pm = len(pm_shown)
        summary = (
            f"{preamble}"
            f"No content blocks from semantic search, but {n_pm} "
            f"record{'s' if n_pm != 1 else ''} found via keyword matching. "
            "Review the record names below and fetch the most relevant "
            "one(s) directly.\n\n"
            f"{entity_notes}"
        )
    tail_chars = len(compose_result_tail(shown_records, shown_candidates)) + len(pm_hint)
    return _ResultFrame(
        summary=summary,
        candidate_suffix=candidate_suffix,
        tail_chars=tail_chars,
        shown_records=shown_records,
        final_results=final_results,
        coverage=coverage,
        plan=plan,
    )


def _note_provenance(
    state: "ChatState",
    semantic_units: list[dict[str, Any]],
    shown: dict[str, Any],
    raw_pattern_records: list[dict[str, Any]],
) -> None:
    """Note which layer surfaced each record this search shows (opt-in trace only).

    A record counts as found by the vector search only when its semantic units
    were shown: one whose hits were cut, listed through the keyword hint, was
    shown by grep alone.
    """
    semantic_vrids = {unit.get("virtual_record_id") for unit in semantic_units}
    grep_vrids = {record.get("virtual_record_id") for record in raw_pattern_records}
    shown_refs = [
        (
            vrid,
            record.get("id") or record.get("_key"),
            record.get("record_name") or record.get("recordName"),
        )
        for vrid, record in shown.items() if isinstance(record, dict)
    ]
    note_retrieved_by(state, "vector", [ref for ref in shown_refs if ref[0] in semantic_vrids])
    note_retrieved_by(state, "pattern_match", [ref for ref in shown_refs if ref[0] in grep_vrids])


def resolve_entity_filter_groups(
    state: "ChatState",
    entity_ids: list[str] | None,
) -> dict[str, list[str]]:
    """Turn department/category/topic/language ``entity_ids`` returned by
    ``search_entities`` in this request into a ``filter_groups``-shaped dict. Graph filters match entity
    names, never ids, so each id is resolved through the cache
    ``search_entities`` populated; ids with no cache entry are dropped.
    """
    filters: dict[str, list[str]] = {}
    if not entity_ids:
        return filters
    id_to_key: dict[str, tuple[str, str]] = state.get(ENTITY_ID_FILTER_KEY_CACHE_KEY) or {}
    for entity_id in entity_ids:
        cached = id_to_key.get(entity_id)
        if not cached:
            continue
        filter_key, entity_name = cached
        bucket = filters.setdefault(filter_key, [])
        if entity_name not in bucket:
            bucket.append(entity_name)
    return filters


def resolve_record_scoped_entities(
    state: "ChatState", entity_ids: list[str] | None,
) -> list[tuple[str, str]]:
    """``(entity_id, entity_type)`` for the ``entity_ids`` that are record
    groups, subcategories, people or organisations returned by ``search_entities`` in this request.
    They have no name-based graph filter, so they become a permission-checked
    ``virtualRecordId`` allow-list (``resolve_entity_virtual_ids``) passed to
    the retrieval service as ``virtual_record_ids_from_tool``.
    """
    if not entity_ids:
        return []
    known = _record_scoped_known(state)
    return [(entity_id, known[entity_id]) for entity_id in entity_ids if entity_id in known]


def _selected_record_groups(state: "ChatState") -> list[str]:
    filters = state.get("filters") or {}
    return [group for group in filters.get("recordGroups") or [] if isinstance(group, str) and group]


def _record_scoped_known(state: "ChatState") -> dict[str, str]:
    """Record-scoped entity ids this turn knows: those ``search_entities`` or
    ``navigate`` returned, and the record groups the conversation is limited
    to, which the prompt lists by id. ``resolve_entity_virtual_ids`` checks
    access to every record of each either way."""
    known = dict.fromkeys(_selected_record_groups(state), RECORD_GROUP_ENTITY_TYPE)
    known.update(state.get(RECORD_SCOPED_ENTITY_CACHE_KEY) or {})
    return known


def names_the_whole_selection(state: "ChatState", entity_ids: list[str] | None) -> bool:
    """Whether ``entity_ids`` are exactly the record groups the conversation is
    limited to, with nothing else selected. The selection filter then already
    searches all of them, without the resolver's record cap."""
    requested = {entity_id for entity_id in entity_ids or [] if entity_id}
    if not requested or requested != set(_selected_record_groups(state)):
        return False
    scope = search_scope(state)
    return not (
        scope.app_ids or scope.kb_ids
        or scope.passthrough.get("records") or scope.passthrough.get("recordsExact")
    )


def unresolved_entity_ids(state: "ChatState", entity_ids: list[str] | None) -> list[str]:
    """``entity_ids`` that can scope nothing: not returned by ``search_entities``
    or ``navigate`` in this request nor selected, or record ids, which have no scope."""
    name_filtered: dict[str, Any] = state.get(ENTITY_ID_FILTER_KEY_CACHE_KEY) or {}
    record_scoped = _record_scoped_known(state)
    return [
        entity_id
        for entity_id in dict.fromkeys(entity_ids or [])
        if entity_id and entity_id not in name_filtered and entity_id not in record_scoped
    ]


def _with_gap(incomplete: str | None, answer: dict[str, Any]) -> str | None:
    """``incomplete`` joined with what ``answer`` could not search: its ``searchIncomplete``, and storage loss read from
    the structured flag (an answer keeps one ``searchIncomplete``, which may name another gap)."""
    gap = incomplete or answer.get("searchIncomplete") or None
    if answer.get(degraded_notice.STORAGE_INCOMPLETE_FLAG) is True and not (gap or "").startswith(
        degraded_notice.STORAGE_INCOMPLETE_MESSAGE,
    ):
        gap = f"{degraded_notice.STORAGE_INCOMPLETE_MESSAGE} {gap}" if gap else degraded_notice.STORAGE_INCOMPLETE_MESSAGE
    return gap


def _entity_notes(
    *,
    unknown_entity_ids: list[str],
    filter_dropped: bool,
    record_scope_applied: bool,
    filter_search_gap: str | None = None,
    scope_truncated: bool,
    entities_skipped: int = 0,
    selection_named: bool = False,
) -> str:
    notes: list[str] = [SELECTION_IS_THE_SCOPE_NOTE] if selection_named else []
    if unknown_entity_ids:
        notes.append(
            f"Note: entity_ids {unknown_entity_ids} can scope nothing in this turn and "
            "were ignored; the other entity_ids still scope these results."
        )
    if filter_dropped:
        scope_left = (
            " The record group/subcategory/person/organization scope still applies." if record_scope_applied else ""
        )
        if filter_search_gap:
            # That search was incomplete: "nothing matched" is not known, and the model must not read it so.
            notes.append(
                "Note: the search inside the requested department/category/topic/language found nothing, but it was "
                f"incomplete ({filter_search_gap.rstrip('.')}), so a match inside it may still exist. These results are "
                f"NOT limited to it.{scope_left}"
            )
        else:
            notes.append(
                "Note: nothing matched inside the requested department/category/topic/"
                f"language, so these results are NOT limited to it.{scope_left}"
            )
    if scope_truncated:
        notes.append(
            "Note: the requested record group/subcategory/person/organization has more records than one "
            "search can cover, so only part of its accessible records were searched."
        )
    if entities_skipped:
        notes.append(
            f"Note: only the first {SEARCH_SCOPE_MAX_ENTITIES} record group/subcategory/person/organization "
            f"entity_ids scoped this search; {entities_skipped} more record group/subcategory/person/organization "
            "entity_ids were not applied. Search them separately. Department, category, "
            "topic and language entity_ids are not limited."
        )
    return "".join(f"{note}\n\n" for note in notes)


TITLE_LOOKUP_GAP_NOTE = (
    "Note: the lookup of records by name did not finish, so a record whose content is not "
    "indexed yet may exist even though none is listed here. That lookup only adds records "
    "found by name and says nothing about access: do not tell the user a source or "
    "collection is unavailable, or ask them to restore access, because of it."
)
# The entity search keeps its own 4 s deadline, plus a wait for the user's grants of at most
# ACCESS_RESOLVE_CAP_SECONDS outside it; this only stops a lookup that hangs past both.
_TITLE_LOOKUP_TIMEOUT_SECONDS = SEARCH_DEADLINE_SECONDS + ACCESS_RESOLVE_CAP_SECONDS + 2.0


async def _unindexed_title_matches(
    state: "ChatState", query: str, source_ids: list[str] | None, scope: TitleScope, log: logging.Logger,
) -> list[UnindexedMatch] | None:
    """Records matching ``query`` by name whose content is not indexed yet, found
    with the access context and scope the entity tools use, and held to a
    delegated caller's access. None when the lookup failed or timed out: the
    content answer stands without it."""
    try:
        context = await load_entity_access_context(state, source_ids)
        return await asyncio.wait_for(
            find_title_matches(state["entity_vector_store"], state["graph_provider"], context, query, scope),
            timeout=_TITLE_LOOKUP_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        # The content answer stands without it. Text-free: the title check's embedding error is the provider's body.
        log_failure(log, "title_lookup.failed", exc, include_error_text=False)
        return None


def _search_gap_notes(
    *, failed_sources: int, search_incomplete: str | None, titles_failed: bool = False,
) -> str:
    """Notes for a search that returned results but did not cover everything."""
    notes: list[str] = []
    if titles_failed:
        notes.append(TITLE_LOOKUP_GAP_NOTE)
    if failed_sources:
        notes.append(
            f"Note: {failed_sources} of the sources you named could not be searched; "
            "these results come from the rest."
        )
    if search_incomplete:
        notes.append(
            f"Note: {search_incomplete} A document missing here may still exist; "
            "search again before saying it does not."
        )
    return "".join(f"{note}\n\n" for note in notes)


async def _outside_dates_found(
    task: asyncio.Task[Any],
    time_range: dict[str, int],
    *,
    shown: list[dict[str, Any]],
    shown_records: dict[str, Any],
    log: logging.Logger,
) -> list[OutsideDatesRecord]:
    """What the search without dates (``task``) found that the bounds
    ``time_range`` left out, apart from what the bounded search shows."""
    found = await task
    if found is None:
        return []
    results, records, error = found
    if error is not None:
        log.info("knowledgegraph__search: the search without dates found nothing to add: %s", error)
        return []
    shown_virtual_ids, shown_record_ids = shown_ids(shown, shown_records)
    return pick_outside_dates(
        {"searchResults": results, "virtual_to_record_map": records},
        time_range,
        shown_virtual_ids=shown_virtual_ids,
        shown_record_ids=shown_record_ids,
    )


def unknown_entity_ids_error(unknown: list[str]) -> str:
    """None of the ``entity_ids`` can scope a search: an invalid call."""
    return json.dumps({
        "status": "error",
        "message": UNKNOWN_ENTITY_IDS_MESSAGE.format(ids=unknown),
        "error_code": INVALID_CALL,
    })


def unknown_sources_error(requested: list[str], scope: KnowledgeScope) -> str:
    """KN-04: none of the ``source_ids`` is one of the scope's sources; the error names the ones it has."""
    known = [*scope.app_ids, *scope.kb_ids]
    return json.dumps({
        "status": "error",
        "error_code": INVALID_CALL,
        "message": (
            f"None of the source_ids {requested} is one of this agent's knowledge sources, so nothing was "
            f"searched. Use IDs from the Knowledge Sources section ({', '.join(known)}), or omit source_ids "
            "to search all of them."
        ),
    })


def normalize_source_ids(value: Any) -> list[str] | None:
    """Normalize source_ids parameter (a string or list of strings)."""
    if value is None:
        return None
    if isinstance(value, str):
        v = value.strip()
        return [v] if v else None
    if isinstance(value, list):
        filtered = [str(v).strip() for v in value if v]
        return filtered if filtered else None
    return None


async def execute_search(
    state: "ChatState",
    query: str | None,
    source_ids: list[str] | None = None,
    *,
    created_after: str | None = None,
    created_before: str | None = None,
    modified_after: str | None = None,
    modified_before: str | None = None,
    entity_ids: list[str] | None = None,
    scope_virtual_record_ids: list[str] | None = None,
    preamble: str = "",
    response_format: str | None = None,
    people: list[dict] | None = None,
) -> str | list[Part]:
    """Run semantic search over the agent's knowledge scope (see
    `_execute_search`).

    ``people`` are ``filters.people`` clauses the tool's own argument resolved to
    (``ops/people_args``): they hold with the turn's people, in every search below.

    ``response_format`` (``ops/search_budget``): ``concise`` (the default) or
    ``detailed``; anything else is an actionable error and searches nothing.

    ``scope_virtual_record_ids`` is a scope the caller already resolved and
    permission-checked (``search_by_entities``): the search runs inside it, an
    empty one searches nothing, and grep, which knows no such scope, stays off.
    ``preamble`` opens the result: the rendered text, where it counts toward
    the result size, or the ``entities`` field of a JSON result.

    Without a scope, dates over a span longer than a month run the timeline
    tool's search instead (``ops/timeline.automatic_timeline_search``).

    With dates, the same search also runs once without them, and its best
    matches written outside the dates are listed after the results
    (``ops/outside_dates``). An upper bound that is a calendar date of the
    agent's own today or later is not applied
    (``ops/time_range.upper_bounds_before_today``).
    """
    format_error = response_format_error(response_format)
    if format_error is not None:
        return format_error
    response_format = run_response_format(state, response_format)  # type: ignore[arg-type]
    if state:
        from app.agents.actions.knowledge_graph.ops.time_range import (
            agent_today_start,
            upper_bounds_before_today,
        )

        created_before, modified_before = upper_bounds_before_today(
            agent_today_start(state),
            created_after=created_after, created_before=created_before,
            modified_after=modified_after, modified_before=modified_before,
        )
    # One scope computation per filter key for this call, shared by the content searches under people or types
    # (``allowed_scope``); whatever is still running when the call returns is cancelled.
    flights = ScopeFlights()
    try:
        return await _search_with_flights(
            state, query, source_ids, flights,
            created_after=created_after, created_before=created_before,
            modified_after=modified_after, modified_before=modified_before,
            entity_ids=entity_ids, scope_virtual_record_ids=scope_virtual_record_ids, preamble=preamble,
            response_format=response_format, people=people,
        )
    finally:
        await flights.cancel_all()


async def _search_with_flights(
    state: "ChatState",
    query: str | None,
    source_ids: list[str] | None,
    flights: ScopeFlights,
    *,
    created_after: str | None,
    created_before: str | None,
    modified_after: str | None,
    modified_before: str | None,
    entity_ids: list[str] | None,
    scope_virtual_record_ids: list[str] | None,
    preamble: str,
    response_format: str | None,
    people: list[dict] | None = None,
) -> str | list[Part]:
    if scope_virtual_record_ids is None:
        from app.agents.actions.knowledge_graph.ops.timeline import (
            automatic_timeline_search,
        )

        timeline = await automatic_timeline_search(
            state, query,
            created_after=created_after, created_before=created_before,
            modified_after=modified_after, modified_before=modified_before,
            source_ids=source_ids, entity_ids=entity_ids, people=people,
        )
        if timeline is not None:
            return timeline
    result = await _execute_search(
        state, query, source_ids,
        created_after=created_after, created_before=created_before,
        modified_after=modified_after, modified_before=modified_before,
        entity_ids=entity_ids, scope_virtual_record_ids=scope_virtual_record_ids, preamble=preamble,
        response_format=response_format, scope_flights=flights, people=people,
    )
    return with_json_preamble(result, preamble)


def with_json_preamble(result: str | list[Part], preamble: str) -> str | list[Part]:
    """A JSON result (an empty or failed search) with ``preamble`` as its
    ``entities`` field; a rendered result already opens with it."""
    if not preamble or not isinstance(result, str) or not result.startswith("{"):
        return result
    try:
        payload = json.loads(result)
    except ValueError:
        return result
    if not isinstance(payload, dict):
        return result
    return json.dumps({"entities": preamble.strip(), **payload})


@dataclass
class _Reviewed:
    """What a call found, after the review of ``edition_services.review_retrieved`` (the same, with no review)."""

    results: list[dict[str, Any]]
    records: dict[str, Any]
    keyword: list[dict[str, Any]]
    outside_dates: list[OutsideDatesRecord]
    unindexed: list[UnindexedMatch]
    notice: str | None = None
    dropped: str | None = None
    #: Virtual record ids the review left out: no enrichment of a kept record names them.
    withheld: frozenset[str] = frozenset()
    #: The record ids of what the review left out, for the lists that name records by id alone (pending records).
    withheld_ids: frozenset[str] = frozenset()
    #: The record the review chose to cite, by virtual record id, for the keyword hits merged after the review.
    cite_as: dict[str, str] = dataclasses.field(default_factory=dict)


async def _review_found(
    state: "ChatState",
    call_id: str,
    admissions: list[Any],
    found: _Reviewed,
    deadline: ReviewDeadline,
    *,
    narrowing: list[str] | None,
    requery: Callable[[list[str]], Awaitable[tuple[list[dict[str, Any]], dict[str, Any]]]],
) -> _Reviewed:
    """``found`` after the review, before anything of it is rendered or remembered: the records the review keeps,
    in every channel that names a record, the copy it chose to cite, and the hits of the narrowed second search
    it asked for. ``deadline`` was taken when the last of those channels was known. ``dropped`` is the notice that
    stands for the whole call when a strict request's review failed."""
    cited = {vrid: rid for vrid, record in found.records.items() if (rid := reviewed_record_id_of(record))}
    review = await review_call(
        state, call_id,
        RetrievedResults(
            ranked=vrids_of(found.results),
            keyword=vrids_of(found.keyword, key=lambda raw: raw.get("virtual_record_id")),
            outside_dates=vrids_of(found.outside_dates, key=lambda o: o.virtual_record_id),
            unindexed=vrids_of(found.unindexed, key=lambda m: m.virtual_record_id),
            admission=ReviewAdmission(admissions, cited), cited=cited,
        ),
        deadline,
        records=found.records,
    )
    if review.dropped:
        return dataclasses.replace(found, dropped=dropped_result(review))
    if review.keep is None and not review.cite_docs and not review.requery_vrids:
        return found
    results = keep_items(review, found.results)
    records = with_cited_docs(review, found.records)
    again = await requery_chosen(state, call_id, review, requery, narrowing=narrowing)
    results, records = merge_requeried(results, records, again)
    chosen = {**review.cite_docs, **again.cited}
    withheld = withheld_by(review, vrids_of_found(found), again)
    withheld_ids = {
        rid for rid in (
            *(m.record_id for m in found.unindexed if m.virtual_record_id in withheld),
            *(o.record_id for o in found.outside_dates if o.virtual_record_id in withheld),
            *(reviewed_record_id_of(doc) for vrid, doc in found.records.items() if vrid in withheld),
        ) if rid
    }
    return _Reviewed(
        results=results,
        records=records,
        keyword=keep_items(review, found.keyword, key=lambda raw: raw.get("virtual_record_id")),
        outside_dates=[
            _with_cited_record(o, review) for o in keep_items(review, found.outside_dates, key=lambda o: o.virtual_record_id)
        ],
        unindexed=[
            cited for m in keep_items(review, found.unindexed, key=lambda m: m.virtual_record_id)
            if (cited := _title_match_as_cited(m, chosen)) is not None
        ],
        notice=again.notice,
        withheld=withheld,
        withheld_ids=frozenset(withheld_ids),
        cite_as={vrid: rid for vrid, doc in chosen.items() if (rid := reviewed_record_id_of(doc))},
    )


def vrids_of_found(found: _Reviewed) -> tuple[str, ...]:
    """Every virtual record id the call found, in any channel."""
    return tuple(dict.fromkeys((
        *vrids_of(found.results),
        *vrids_of(found.keyword, key=lambda raw: raw.get("virtual_record_id")),
        *vrids_of(found.outside_dates, key=lambda o: o.virtual_record_id),
        *vrids_of(found.unindexed, key=lambda m: m.virtual_record_id),
    )))


def _title_match_as_cited(match: UnindexedMatch, chosen: Mapping[str, dict[str, Any]]) -> UnindexedMatch | None:
    """``match`` as the copy the review chose to cite for its record: that copy's id, name, app and status. None when
    that copy's content is searchable, so it is no match by name only (the review asks a second search for its
    passages)."""
    doc = chosen.get(match.virtual_record_id or "")
    if doc is None:
        return match
    if is_searchable_record(doc):
        return None
    return dataclasses.replace(
        match,
        record_id=reviewed_record_id_of(doc) or match.record_id,
        name=" ".join(str(doc.get("recordName") or match.name).split()),
        indexing_status=doc.get("indexingStatus") or match.indexing_status,
        connector=doc.get("connectorName") or match.connector,
        connector_id=doc.get("connectorId") or match.connector_id,
        record_type=doc.get("recordType") or match.record_type,
    )


def _with_cited_record(item: OutsideDatesRecord, review: CallReview) -> OutsideDatesRecord:
    doc = review.cite_docs.get(item.virtual_record_id)
    if doc is None:
        return item
    return dataclasses.replace(item, record=doc, record_id=reviewed_record_id_of(doc) or item.record_id)


async def _execute_search(
    state: "ChatState",
    query: str | None,
    source_ids: list[str] | None = None,
    *,
    created_after: str | None = None,
    created_before: str | None = None,
    modified_after: str | None = None,
    modified_before: str | None = None,
    entity_ids: list[str] | None = None,
    scope_virtual_record_ids: list[str] | None = None,
    preamble: str = "",
    response_format: str | None = None,
    scope_flights: ScopeFlights | None = None,
    people: list[dict] | None = None,
) -> str | list[Part]:
    """Run semantic search over the agent's knowledge scope.

    ``source_ids`` accepts both app-connector IDs and KB-collection IDs;
    resolution against the agent's configured scope is done here.

    ``created_after``/``created_before``/``modified_after``/``modified_before``
    are optional ISO 8601 date bounds (see ``ops/time_range.parse_time_range``)
    that narrow results to records whose source creation/last-modified
    timestamp falls in the given window. Applied as a hard pre-filter at the
    graph permission-scoping step, before vector search ever runs.

    ``entity_ids`` narrows results to records connected to specific
    departments/categories/topics/languages, or to the accessible records of a
    record group or subcategory. IDs must come from a ``search_entities`` call
    in this request: if none is recognised the call fails without searching,
    and unrecognised ones next to recognised ones are named in a note. A record
    group or subcategory that resolves to zero accessible records reports "no
    results", and a failed permission lookup reports an error — neither
    silently widens to an unscoped search.

    Returns a plain-text string suitable for LLM consumption (same format as
    the legacy retrieval tool).
    """
    if not query:
        return json.dumps({
            "status": "error",
            "message": "No search query provided",
        })

    if not state:
        return json.dumps({
            "status": "error",
            "message": "Tool state not initialized",
        })

    from app.agents.actions.knowledge_graph.ops.time_range import parse_time_range

    own_time_range, time_error = parse_time_range(
        created_after=created_after,
        created_before=created_before,
        modified_after=modified_after,
        modified_before=modified_before,
    )
    if time_error is not None:
        return time_error
    # The turn's dates hold every search; the tool's own only narrow inside them.
    turn_time_range = state.get(TURN_TIME_RANGE_STATE_KEY)
    time_range = intersect_time_ranges(turn_time_range, own_time_range)

    # Declared outside the try so the finally can always cancel them.
    pattern_match_task: asyncio.Task[list[dict[str, Any]]] | None = None
    # The same search without its date bounds (``ops/outside_dates``).
    outside_dates_task: asyncio.Task[Any] | None = None
    # Records matching by name whose content is not indexed yet (None: failed).
    title_task: asyncio.Task[list[UnindexedMatch] | None] | None = None
    grep_coverage = PatternMatchCoverage()
    # The answer's label names the records shown, not those only counted, and who reads the answer may not be able to open
    # them: with a label, nothing says how many more there are.
    say_how_many = not current_ledger().labels
    try:
        logger_instance = state.get("logger", logger)
        logger_instance.info("knowledgegraph__search: query_chars=%d", len(query))

        retrieval_service = state.get("retrieval_service")
        graph_provider = state.get("graph_provider")
        config_service = state.get("config_service")

        if not retrieval_service or not graph_provider:
            return json.dumps({"status": "error", "message": "Retrieval services not available"})

        org_id = state.get("org_id", "")
        user_id = knowledge_user_id_of(state)
        is_placeholder_agent = bool(state.get("is_placeholder_agent", False))

        source_ids_norm = normalize_source_ids(source_ids)

        agent_filters = state.get("filters", {}) or {}
        base_scope = search_scope(state)

        explicit_ids = bool(source_ids_norm)
        narrowed_scope: KnowledgeScope | None = None
        if explicit_ids:
            candidate = base_scope.narrow_to(source_ids_norm)
            if candidate is not base_scope:
                narrowed_scope = candidate
        if explicit_ids and narrowed_scope is None and not base_scope.has_selection and not base_scope.is_empty():
            # KN-04: searching the whole scope instead would answer as if the named sources had been searched.
            return unknown_sources_error(source_ids_norm or [], base_scope)
        resolved_scope = narrowed_scope if narrowed_scope is not None else base_scope

        total_sources = len(base_scope.app_ids) + len(base_scope.kb_ids)
        adjusted_limit = 50 if total_sources <= 1 else (
            100 // min(total_sources, _MAX_RETRIEVAL_SOURCES_DIVISOR)
        )

        filter_groups = resolved_scope.to_filter_groups()
        resolved_apps = list(narrowed_scope.app_ids) if narrowed_scope else []
        resolved_kbs = list(narrowed_scope.kb_ids) if narrowed_scope else []

        selection_named = names_the_whole_selection(state, entity_ids)
        if selection_named:
            entity_ids = None
        requested_entity_ids = [e for e in dict.fromkeys(entity_ids or []) if e]
        unknown_entity_ids = unresolved_entity_ids(state, requested_entity_ids)
        if requested_entity_ids and len(unknown_entity_ids) == len(requested_entity_ids):
            # Searching anyway would return unscoped results the model would
            # present as the entity's.
            return unknown_entity_ids_error(unknown_entity_ids)

        entity_filter_groups = resolve_entity_filter_groups(state, entity_ids)

        record_scoped_entities = resolve_record_scoped_entities(state, entity_ids)
        virtual_record_ids_from_tool: list[str] | None = None
        entity_scope_truncated = False
        entities_skipped = 0
        if record_scoped_entities:
            try:
                entity_scope = await resolve_entity_virtual_ids(
                    state, record_scoped_entities,
                )
            except EntityAccessError:
                logger_instance.warning(
                    "knowledgegraph__search: entity scoping failed", exc_info=True,
                )
                return json.dumps({
                    "status": "error",
                    "message": "Could not scope the search to the requested entities — try again.",
                })
            virtual_record_ids_from_tool = entity_scope.virtual_ids
            entity_scope_truncated = entity_scope.truncated
            entities_skipped = entity_scope.entities_skipped
            if not virtual_record_ids_from_tool:
                # Every requested entity resolved to zero accessible
                # records — report that plainly rather than silently
                # falling through to an unscoped, org-wide search.
                message = (
                    ENTITY_SCOPE_INCOMPLETE_MESSAGE
                    if entity_scope_truncated or entities_skipped
                    else "No accessible records found for the requested entities."
                )
                skipped_note = _entity_notes(
                    unknown_entity_ids=[], filter_dropped=False, record_scope_applied=False,
                    scope_truncated=False, entities_skipped=entities_skipped,
                ).strip()
                return json.dumps({
                    "status": "success",
                    "message": f"{message}\n\n{skipped_note}" if skipped_note else message,
                    "results": [],
                    "result_count": 0,
                })

        if scope_virtual_record_ids is not None:
            scoped = list(dict.fromkeys(vrid for vrid in scope_virtual_record_ids if vrid))
            if virtual_record_ids_from_tool is not None:
                within = set(virtual_record_ids_from_tool)
                scoped = [vrid for vrid in scoped if vrid in within]
            if not scoped:
                # Retrieval reads an empty id list as no restriction at all.
                return json.dumps({
                    "status": "success",
                    "message": "No readable records in this search's scope.",
                    "results": [],
                    "result_count": 0,
                })
            virtual_record_ids_from_tool = scoped

        outside_dates: list[OutsideDatesRecord] = []
        unindexed: list[UnindexedMatch] = []
        # What a review left out, once it has run (nothing before): kept out of every list below.
        review_withheld: frozenset[str] = frozenset()
        review_withheld_ids: frozenset[str] = frozenset()
        review_cite_as: dict[str, str] = {}
        review_notice_text: str | None = None
        title_lookup_failed = False
        choice: HitChoice | None = None

        def _outside_dates_text() -> str:
            """The records the date bounds left out, listed for the model."""
            return outside_dates_for_model(state, outside_dates, FETCH_RECORD_TOOL_NAME)

        def _review_note() -> str:
            """Why a record the review chose is missing from this answer, once the review has said so."""
            return f"\n\n{review_notice_text}" if review_notice_text else ""

        def _empty_result() -> str:
            if failed_sources:
                # Nothing found where the search ran, but some sources were never searched.
                return json.dumps({
                    "status": "error",
                    "message": (
                        f"{failed_sources} of the sources you named could not be searched "
                        "and the rest returned nothing, so this does not show the information is missing. "
                        "Try again, or search with source_ids omitted."
                    ) + _outside_dates_text() + choice_note(choice) + _review_note(),
                    "results": [],
                    "result_count": 0,
                })
            if search_incomplete:
                return json.dumps({
                    "status": "error",
                    "message": (
                        f"{search_incomplete} The rest returned nothing, so this does not show "
                        "the information is missing. Try again."
                    ) + _outside_dates_text() + choice_note(choice) + _review_note(),
                    "results": [],
                    "result_count": 0,
                })
            message = "No results found"
            # The model picks sources by name, and a name rarely says what a
            # source holds, so an empty narrowed search says little about
            # whether the answer exists. source_ids stays a hard filter; the
            # model is told to look everywhere before concluding, as with dates.
            if narrowed_scope is not None and filter_groups != base_scope.to_filter_groups():
                message = NARROWED_SEARCH_EMPTY_MESSAGE
            notes = _entity_notes(
                unknown_entity_ids=unknown_entity_ids,
                selection_named=selection_named,
                filter_dropped=False,
                record_scope_applied=bool(virtual_record_ids_from_tool),
                scope_truncated=entity_scope_truncated,
                entities_skipped=entities_skipped,
            )
            if title_lookup_failed:
                notes += f"{TITLE_LOOKUP_GAP_NOTE}\n\n"
            if notes:
                message = f"{message}\n\n{notes.strip()}"
            coverage_note = render_pattern_match_coverage_note(grep_coverage, say_how_many=say_how_many)
            if coverage_note:
                message = f"{message}{coverage_note}"
            message += _outside_dates_text() + choice_note(choice) + _review_note()
            return json.dumps({
                "status": "success",
                "message": message,
                "results": [],
                "result_count": 0,
            })

        def _targets() -> list[str]:
            """The records the person picked, but for one a review of this call left out."""
            return [rid for rid in targeted_records(agent_filters) if rid not in review_withheld_ids]

        def _remember_by_name(shown: list[UnindexedMatch]) -> None:
            """A record shown by name only is one the model may now pass to fetch."""
            remember_record_ids(state, [m.record_id for m in shown], names={m.record_id: m.name for m in shown})
            note_retrieved_by(state, "entity", [(m.virtual_record_id, m.record_id, m.name) for m in shown])

        async def _no_content_result() -> str:
            """Records matched by name are an answer too; otherwise ``_empty_result``, saying which records the
            search named are still indexing (KN-09): they have no content to find yet."""
            if unindexed:
                max_chars = search_budget(
                    response_format, targeted=targeted_retrieval_enabled(), limit=adjusted_limit,
                    cap=DEFAULT_MAX_RESULT_CHARS,
                ).max_chars
                head = (
                    preamble
                    + _search_gap_notes(failed_sources=failed_sources, search_incomplete=search_incomplete)
                    + "No content blocks matched, but "
                    + (f"{len(unindexed)} records match" if len(unindexed) != 1 else "1 record matches")
                    + " by name.\n\n"
                )
                block, shown = render_title_block(
                    unindexed, max_chars - len(head), get_record_id_shortener_if_enabled(state),
                )
                if shown:
                    _remember_by_name(shown)
                    return head + block + choice_note(choice) + _review_note()
            targets = _targets()
            pending = await pending_records(state, targets)
            empty = _empty_result()
            answer = with_pending(empty, pending, every=len(pending) == len(targets))
            if answer != empty:      # an error answer names none of them
                remember_named(state, [record["recordId"] for record in pending])
            return answer

        # Retrieval treats this key as a control flag, not a filter: with it, an
        # empty scope searches nothing instead of everything the user can reach.
        strict_scope = bool(agent_filters.get(STRICT_SCOPE_FILTER_KEY))
        grep_filters: dict[str, Any] = (
            {**filter_groups, STRICT_SCOPE_FILTER_KEY: True} if strict_scope else filter_groups
        )
        # The user's entity filter scopes every content search of the turn. It is
        # not the tool's own entity filter below, and the retry without that one
        # keeps it.
        request_entity_filters = agent_filters.get("entityFilters")
        # The turn's people and types, with the people the tool's own argument resolved to: every content search
        # below carries them. Grep and title matching do not take them yet, so they stay off rather than show
        # records outside them.
        turn_records = turn_record_filters(with_people_clauses(agent_filters, people))
        # Grep knows nothing of entity scope, so an entity-scoped search would
        # be widened by its hits; it runs only for unscoped-by-entity searches.
        entity_scoped = bool(
            entity_filter_groups or record_scoped_entities or request_entity_filters
            or scope_virtual_record_ids is not None or turn_records
        )
        # Filled by each grep command as it finishes, so a search that stops
        # waiting early (`keywordSearchBudget: "short"`) keeps those matches.
        grep_found: dict[str, dict[str, Any]] = {}
        if config_service is not None and not entity_scoped:
            pattern_match_task = asyncio.create_task(
                run_pattern_match_with_llm_grep(
                    query=query,
                    config_service=config_service,
                    org_id=org_id,
                    user_id=user_id,
                    graph_provider=graph_provider,
                    filters=grep_filters,
                    logger_instance=logger_instance,
                    llm=state.get("llm"),
                    user_query=state.get("query"),
                    on_llm_usage=grep_generation_usage_reporter(state),
                    found=grep_found,
                    coverage=grep_coverage,
                    retrieval_service=retrieval_service,
                    # Dates are applied in the merge, after each connector's cut, which records outside them can fill.
                    cut_before_filters=bool(time_range),
                )
            )

        # Titles are not scoped by entity or date, so a search that is would show
        # records outside it. Runs beside the content search, so it adds no wait.
        if state.get("entity_vector_store") is not None and not entity_scoped and not time_range:
            title_task = spawn_in_request(_unindexed_title_matches(
                state, query,
                [*narrowed_scope.app_ids, *narrowed_scope.kb_ids] if narrowed_scope is not None else None,
                TitleScope(reader_user_id=user_id, caller_user_id=caller_user_id_of(state.get("user_info"))),
                logger_instance,
            ))

        # Each search of this call hands over its admission, for the review of what the call found.
        review_call_id = uuid.uuid4().hex
        review_admissions: list[Any] | None = [] if reviewing(state) else None
        is_service_account = bool(state.get("is_service_account", False))
        fan_out_sources = explicit_ids and (len(resolved_apps) > 1 or len(resolved_kbs) > 1)
        per_source_fan_out = fan_out_sources
        failed_sources = 0
        # Set when a search that answered could not reach part of the index.
        search_incomplete: str | None = None
        # How a Private mode reranks and cuts these results; set by the searches, None elsewhere.
        evidence_plan: Any = None

        async def _search_one(
            fg: dict[str, list[str]],
            entity_fg: dict[str, list[str]],
            vrids: list[str] | None,
            bounds: dict[str, int] | None,
            limit: int,
        ) -> dict[str, Any] | None:
            nonlocal evidence_plan
            filter_groups_for_call: dict[str, Any] = merge_filter_groups(fg, entity_fg)
            if strict_scope:
                filter_groups_for_call[STRICT_SCOPE_FILTER_KEY] = True
            if request_entity_filters:
                filter_groups_for_call["entityFilters"] = request_entity_filters
            filter_groups_for_call.update(turn_records)
            result = await retrieval_service.search_with_filters(
                queries=[query],
                org_id=org_id,
                user_id=user_id,
                limit=limit,
                filter_groups=filter_groups_for_call,
                # The search without the tool's dates still keeps the turn's.
                time_range=intersect_time_ranges(turn_time_range, bounds),
                virtual_record_ids_from_tool=vrids,
                caller_user_id=caller_user_id_of(state.get("user_info")),
                people_self_user_id=token_user_id_of(state),
                **({"scope_flights": scope_flights} if scope_flights is not None else {}),
                **({"code_vector_scope": scope} if (scope := state.get("code_vector_scope")) else {}),
                **({} if review_admissions is None else {"admission_sink": review_admissions}),
                evidence_for=query,
                # A hosted rerank keeps one search's count and a fan-out has one per source: no such plan is asked for.
                **({"hosted_rerank": False} if fan_out_sources else {}),
            )
            if isinstance(result, dict) and result.get("evidencePlan") is not None:
                evidence_plan = result["evidencePlan"]
            return result

        async def _attempt(
            entity_fg: dict[str, list[str]],
            vrids: list[str] | None = None,
            *,
            bounds: dict[str, int] | None = time_range,
            limit: int = adjusted_limit,
            record_gaps: bool = True,
        ) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
            """Run one full search attempt (fan-out or single) with *entity_fg*
            as the entity filter and *vrids* (record_group scoping, if any) to
            apply. Returns ``(search_results, virtual_to_record_map,
            error_json)`` — *error_json* is set only for a genuine service
            error; an empty-but-successful result returns ``([], {}, None)``
            so the caller can decide whether to retry. *failed_sources* is
            reset per attempt, so it always describes the attempt whose
            results the caller keeps.

            *bounds* and *limit* are each search's date bounds and hits.
            Without *record_gaps* (the search without dates, run beside the
            main one) the attempt leaves *failed_sources* and
            *search_incomplete* alone: they describe the results shown.
            """
            failed = 0
            incomplete: str | None = None

            def _keep_gaps() -> None:
                nonlocal failed_sources, search_incomplete
                if record_gaps:
                    search_incomplete = incomplete
                    if fan_out_sources:
                        failed_sources = failed

            if fan_out_sources:
                tasks: list[Any] = []
                for app_id in resolved_apps:
                    tasks.append(_search_one(
                        resolved_scope.to_filter_groups_for_source(
                            app_id=app_id, placeholder_agent=is_placeholder_agent,
                        ),
                        entity_fg,
                        vrids,
                        bounds,
                        limit,
                    ))
                for kb_id in resolved_kbs:
                    tasks.append(_search_one(
                        resolved_scope.to_filter_groups_for_source(
                            kb_id=kb_id, placeholder_agent=is_placeholder_agent,
                        ),
                        entity_fg,
                        vrids,
                        bounds,
                        limit,
                    ))

                raw_results = await asyncio.gather(*tasks, return_exceptions=True)
                per_source: list[CollectionResults] = []
                attempt_map: dict[str, Any] = {}
                any_success = False
                error_status: int | None = None
                error_message = "Retrieval service unavailable"

                for raw in raw_results:
                    if isinstance(raw, STORE_FAILURES):
                        raise raw
                    if isinstance(raw, Exception):
                        logger_instance.warning("Per-source search failed: %s", raw, exc_info=raw)
                        failed += 1
                        continue
                    if raw is None:
                        failed += 1
                        continue
                    status_code = raw.get("status_code", 200)
                    if status_code in _RETRIEVAL_ERROR_STATUS_CODES:
                        failed += 1
                        error_status = error_status or status_code
                        error_message = raw.get("message", error_message)
                        continue
                    any_success = True
                    incomplete = _with_gap(incomplete, raw)
                    hits = raw.get("searchResults", [])
                    per_source.append(CollectionResults(
                        collection_name=f"source-{len(per_source)}",
                        results=hits,
                    ))
                    attempt_map.update(raw.get("virtual_to_record_map", {}))

                _keep_gaps()
                if not any_success:
                    if error_status is not None:
                        return [], {}, json.dumps({
                            "status": "error",
                            "status_code": error_status,
                            "message": error_message,
                        })
                    # Every source raised or returned nothing: nothing was searched.
                    return [], {}, json.dumps({"status": "error", "message": error_message})
                return _fuse_sources(per_source), attempt_map, None

            _keep_gaps()
            results = await _search_one(filter_groups, entity_fg, vrids, bounds, limit)
            if results is None:
                return [], {}, json.dumps({"status": "error", "message": "Retrieval service returned no results"})
            status_code = results.get("status_code", 200)
            if status_code in _RETRIEVAL_ERROR_STATUS_CODES:
                return [], {}, json.dumps({
                    "status": "error",
                    "status_code": status_code,
                    "message": results.get("message", "Retrieval service unavailable"),
                })
            incomplete = _with_gap(None, results)
            _keep_gaps()
            return results.get("searchResults", []), results.get("virtual_to_record_map", {}), None

        entity_filter_dropped = False
        # What kept the entity-filtered search from being a full negative, when its retry's results are shown instead.
        entity_search_gap: str | None = None

        def _search_without_dates(entity_fg: dict[str, list[str]]) -> asyncio.Task[Any]:
            """The same search without its dates, with the entity filter of the
            results shown: the matches the dates left out (ops/outside_dates)."""
            return asyncio.create_task(quietly(_attempt(
                entity_fg, virtual_record_ids_from_tool,
                bounds=None, limit=OUTSIDE_DATES_SEARCH_LIMIT, record_gaps=False,
            ), logger_instance))

        # Only the tool's own dates have an outside: the turn's are never left.
        if wants_outside_dates(own_time_range):
            # Beside the main search, so it adds no wait of its own.
            outside_dates_task = _search_without_dates(entity_filter_groups)
        search_results, virtual_to_record_map, error_json = await _attempt(
            entity_filter_groups, virtual_record_ids_from_tool,
        )
        if error_json is not None:
            await cancel_task_if_running(pattern_match_task)
            return error_json

        # Entity filters are a hard AND constraint at the graph layer — if no
        # accessible record has a belongsTo* edge to the entity (e.g. an
        # extraction/linking gap), the candidate set is empty even though
        # content-matching documents exist. Retry once without them, and say
        # so in the result so the model does not treat it as entity-scoped.
        if not search_results and entity_filter_groups:
            logger_instance.info(
                "knowledgegraph__search: entity-filtered search returned zero "
                "results (query_chars=%d, filter_groups=%d) — retrying without entity filters",
                len(query), len(entity_filter_groups),
            )
            # Only the name-based filter is dropped — record-scoped entities
            # are already permission-checked record membership, so an empty
            # one must still report "no results" instead of broadening.
            first_gaps = (failed_sources, search_incomplete)
            fallback_results, fallback_map, fallback_error = await _attempt(
                {}, virtual_record_ids_from_tool,
            )
            if fallback_error is not None:
                await cancel_task_if_running(pattern_match_task)
                return fallback_error
            if fallback_results:
                search_results, virtual_to_record_map = fallback_results, fallback_map
                entity_filter_dropped = True
                first_failed, first_incomplete = first_gaps
                entity_search_gap = "; ".join(filter(None, (
                    f"{first_failed} of the sources you named could not be searched" if first_failed else None,
                    first_incomplete,
                ))) or None
                if outside_dates_task is not None:
                    # The results shown dropped the entity filter, so the
                    # search without dates drops it too.
                    await cancel_task_if_running(outside_dates_task)
                    outside_dates_task = _search_without_dates({})
            else:
                # The answer reported is still the first attempt's, so are its gaps: storage it could not read
                # keeps "nothing found" from being said.
                failed_sources, search_incomplete = first_gaps

        raw_pattern_records: list[dict[str, Any]] = []
        if pattern_match_task is not None:
            raw_pattern_records = await await_pattern_match(
                pattern_match_task, logger_instance, run_timer=state.get("_run_timer"),
                wait_budget=pattern_match_wait_budget(state.get("keyword_search_budget")),
                found_so_far=grep_found,
                coverage=grep_coverage,
            )
            if raw_pattern_records:
                logger_instance.info(
                    "Pattern match: %d raw record(s)", len(raw_pattern_records),
                )

        if outside_dates_task is not None and time_range:
            outside_dates = await _outside_dates_found(
                outside_dates_task,
                time_range,
                # Not the grep hits: those outside the dates are dropped by the
                # merge below, and those inside are never listed anyway.
                shown=search_results,
                shown_records=virtual_to_record_map,
                log=logger_instance,
            )

        if title_task is not None:
            found_by_name = await title_task
            title_lookup_failed = found_by_name is None
            unindexed = found_by_name or []

        if review_admissions is not None:
            # Everything the call found is known now: the review answers by this moment plus its budget.
            deadline = review_deadline(state)

            async def _requery(vrids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
                again, again_map, again_error = await _attempt(
                    {} if entity_filter_dropped else entity_filter_groups, vrids, record_gaps=False,
                )
                if again_error is not None:
                    raise RuntimeError("the narrowed search failed")
                return again, again_map

            reviewed = await _review_found(
                state, review_call_id, review_admissions,
                _Reviewed(search_results, virtual_to_record_map, raw_pattern_records, outside_dates, unindexed),
                deadline,
                narrowing=virtual_record_ids_from_tool, requery=_requery,
            )
            if reviewed.dropped is not None:
                return reviewed.dropped
            search_results, virtual_to_record_map = reviewed.results, reviewed.records
            raw_pattern_records, outside_dates, unindexed = reviewed.keyword, reviewed.outside_dates, reviewed.unindexed
            review_notice_text = reviewed.notice
            review_withheld, review_withheld_ids = reviewed.withheld, reviewed.withheld_ids
            review_cite_as = reviewed.cite_as
            if review_notice_text and not (search_results or raw_pattern_records or unindexed or outside_dates):
                return dropped_result(CallReview(notice=review_notice_text))

        # After the review: what the review kept, re-searched or chose to cite passes the choice like any match.
        choice = get_chat_extension().hit_choice(state)
        if choice is not None:
            search_results = await choice.matches(search_results, hit_records(virtual_to_record_map))
            by_name = await choice.beside({m.record_id for m in unindexed} | {r.record_id for r in outside_dates})
            if by_name is not None:
                unindexed = [m for m in unindexed if m.record_id in by_name]
                outside_dates = [r for r in outside_dates if r.record_id in by_name]

        if not search_results and not raw_pattern_records:
            return await _no_content_result()

        blob_store = BlobStorage(
            logger=logger_instance,
            config_service=config_service,
            graph_provider=graph_provider,
        )
        is_multimodal_llm = bool(state.get("is_multimodal_llm", False))

        knowledge = await KnowledgeContextBuilder(
            blob_store=blob_store,
            graph_provider=graph_provider,
            org_id=org_id,
            user_id=user_id,
            config_service=config_service,
            connection_sources=connection_sources_of(agent_filters),
            admit_ids=lambda ids: ids_by_turn_filters(state, graph_provider, org_id, ids),
            choice=choice,
        ).build(
            search_results,
            virtual_to_record_map,
            is_multimodal_llm=is_multimodal_llm,
            # A fan-out already gave each source its own limit.
            max_units=None if per_source_fan_out else adjusted_limit,
            withheld=review_withheld,
            evidence=evidence_plan,
        )
        if knowledge.storage_incomplete and not search_incomplete:
            # A record of the page could not be read for the answer: the model is told, as for a partial page.
            search_incomplete = degraded_notice.STORAGE_INCOMPLETE_MESSAGE
        ranked = code_first(knowledge.ranked, virtual_to_record_map)
        reaches_repository = ranked is not knowledge.ranked
        knowledge.ranked = ranked
        virtual_record_id_to_result = knowledge.virtual_record_id_to_result
        # Before the merge adds grep-only records to the map.
        loaded_grep_hits = grep_hits_on_loaded_records(raw_pattern_records, virtual_record_id_to_result)

        pm_record_entries: list[dict[str, Any]] = []
        matched_by_content = set(virtual_record_id_to_result)
        if raw_pattern_records:
            try:
                pm_record_entries = await merge_pattern_match_results(
                    raw_records=raw_pattern_records,
                    virtual_record_id_to_result=virtual_record_id_to_result,
                    user_id=user_id,
                    org_id=org_id,
                    blob_store=blob_store,
                    graph_provider=graph_provider,
                    is_multimodal_llm=is_multimodal_llm,
                    logger_instance=logger_instance,
                    time_range=time_range,
                    filters=grep_filters,
                    config_service=config_service,
                    coverage=grep_coverage,
                    caller_user_id=caller_user_id_of(state.get("user_info")),
                    cite_as=review_cite_as,
                )
                if choice is not None and pm_record_entries:
                    of_entry = {
                        vrid: record_id_of(virtual_record_id_to_result.get(vrid))
                        for vrid in (entry.get("virtual_record_id", "") for entry in pm_record_entries)
                    }
                    shown_too = await choice.beside(set(of_entry.values()))
                    if shown_too is not None:
                        pm_record_entries = [
                            entry for entry in pm_record_entries
                            if of_entry[entry.get("virtual_record_id", "")] in shown_too
                        ]
                        for vrid, record_id in of_entry.items():
                            if record_id not in shown_too:
                                virtual_record_id_to_result.pop(vrid, None)
                if pm_record_entries:
                    logger_instance.info(
                        "Pattern match: %d record(s) found via grep", len(pm_record_entries),
                    )
                    # A grep hit is rendered from its loaded record's text, or
                    # from its graph document when only that was read.
                    grep_records = [
                        virtual_record_id_to_result.get(entry.get("virtual_record_id", ""))
                        for entry in pm_record_entries
                    ]
                    limit_sources = connection_sources_of(agent_filters)
                    await keep_record_text_inside_connection(
                        [r for r in grep_records if isinstance(r, dict) and "block_containers" in r],
                        graph_provider, user_id, org_id, limit_sources,
                        admit_ids=within_choice(
                            choice, lambda ids: ids_by_turn_filters(state, graph_provider, org_id, ids),
                        ),
                    )
                    graph_docs = [r for r in grep_records if isinstance(r, dict) and "block_containers" not in r]
                    await keep_graph_docs_inside_connection(graph_docs, graph_provider, user_id, org_id, limit_sources)
                    await attach_connector_instance_names(graph_provider, graph_docs, limit_sources)
            except Exception as exc:
                logger_instance.warning(
                    "Pattern match merge failed, continuing with semantic results only: %s", error_text(exc),
                )
                # What the merge added may not have passed the choice or the limits after it.
                pm_record_entries = []
                for vrid in virtual_record_id_to_result.keys() - matched_by_content:
                    del virtual_record_id_to_result[vrid]

        # Grep hits can all be dropped by the merge (permissions, time range);
        # that is still an empty search and must answer like one.
        if not knowledge.ranked and not pm_record_entries:
            return await _no_content_result()

        # TARGETED_RETRIEVAL: a smaller result, a few passages per record, and
        # what an earlier search of this request showed giving way to new text.
        targeted = targeted_retrieval_enabled()
        budget = search_budget(
            response_format, targeted=targeted, limit=adjusted_limit, cap=DEFAULT_MAX_RESULT_CHARS,
        )
        result_max_chars, per_record = budget.max_chars, budget.per_record
        passage_cap: PassageCap | None = None
        if targeted and knowledge.ranked:
            passage_cap = cap_passages_per_record(
                knowledge.ranked,
                per_record,
                already_shown=already_shown(state),
            )
            knowledge.ranked = passage_cap.units

        # A grep-only record's header is rendered from its graph document, in the hint below.
        await prepare_shown_fields(
            record for entry in pm_record_entries
            if isinstance(record := virtual_record_id_to_result.get(entry.get("virtual_record_id", "")), dict)
        )
        has_semantic_blocks = bool(knowledge.ranked)
        grep_only_full, grep_only_brief, grep_only_unlisted = pm_record_entries, [], 0
        # The grep-only records are this search's own copies: rendered once for all the sizing below.
        hint_metadata: dict[str, str] = {}
        # With no passages to make room for, every grep-only record keeps its metadata.
        if has_semantic_blocks:
            grep_only_full, grep_only_brief, grep_only_unlisted = split_hint_entries(
                pm_record_entries, virtual_record_id_to_result,
                result_max_chars // _GREP_ONLY_HINT_SHARE,
                max_full=_MAX_FULL_GREP_ONLY_HINTS,
                rendered=hint_metadata,
            )

        def keyword_hint(selection: Selection) -> tuple[list[dict[str, Any]], str]:
            """The grep records named for ``selection``, and the hint naming them.

            A grep hit on a record the fit left out is named too, or nothing
            in the result would point at it.
            """
            coverage_note = render_pattern_match_coverage_note(grep_coverage, say_how_many=say_how_many)
            shown = {unit.get("virtual_record_id") for unit in selection.ranked}
            dropped = [hit for hit in loaded_grep_hits if hit["virtual_record_id"] not in shown]
            entries = [
                *grep_only_full,
                *grep_hits_within(
                    dropped, virtual_record_id_to_result,
                    result_max_chars // _DROPPED_GREP_HINT_SHARE,
                    hint_metadata,
                ),
            ]
            try:
                hint = render_pattern_match_hint(
                    entries, virtual_record_id_to_result,
                    has_semantic_blocks=has_semantic_blocks,
                    max_records=max(len(entries), 1),
                    brief_records=grep_only_brief,
                    unlisted=grep_only_unlisted,
                    rendered=hint_metadata,
                    say_how_many=say_how_many,
                )
            except Exception as exc:
                # The semantic answer above is complete without the hint.
                logger_instance.warning("Pattern match hint failed, omitting it: %s", error_text(exc))
                return [], coverage_note
            return ([*entries, *grep_only_brief] if hint else []), hint + coverage_note

        pm_shown, pm_hint = keyword_hint(Selection(ranked=knowledge.ranked))
        if not has_semantic_blocks and not pm_shown:
            return await _no_content_result()
        # WP100-FU-3: results from one picked record must not hide that another picked one is still being indexed.
        pending = await pending_records(state, _targets())
        entity_notes = _search_gap_notes(
            failed_sources=failed_sources, search_incomplete=search_incomplete,
            titles_failed=title_lookup_failed,
        ) + _entity_notes(
            unknown_entity_ids=unknown_entity_ids,
            selection_named=selection_named,
            filter_dropped=entity_filter_dropped,
            filter_search_gap=entity_search_gap,
            record_scope_applied=bool(virtual_record_ids_from_tool),
            scope_truncated=entity_scope_truncated,
            entities_skipped=entities_skipped,
        )
        if review_notice_text:
            entity_notes += f"{review_notice_text}\n\n"
        # Closes the result; a line at the top points there.
        outside_dates_text = _outside_dates_text()
        if outside_dates_text:
            entity_notes += outside_dates_pointer(len(outside_dates))
        closing = outside_dates_text + choice_note(choice)

        # TEMPORARY token-savings experiment (opt-in, disabled by default —
        # see `ChatQuery.enableRecordIdShortening`) — see `RecordIdShortener`
        # in `utils/chat_helpers.py`. Same shared shortener as
        # navigate/lookup_record/list_files, keyed off tool_state so whichever
        # tool the model calls first mints it.
        record_id_shortener = get_record_id_shortener_if_enabled(state)
        ref_mapper = state.get("citation_ref_mapper")
        if not isinstance(ref_mapper, CitationRefMapper):
            # Stored at once, not after the render: the image warm-up below awaits, and a read running beside
            # this search must mint its refs in this same mapper (see `KnowledgeService.fetch`).
            ref_mapper = state["citation_ref_mapper"] = CitationRefMapper()
        image_budget = state.get("image_budget")
        if not isinstance(image_budget, ImageBudget):
            image_budget = state["image_budget"] = ImageBudget()
        image_admission = admission_from_state(state)
        if is_multimodal_llm:
            # Downscales are decided off the event loop here, so the sizing
            # renders below and the real render only hit the cache.
            await image_admission.warm([
                content
                for unit in knowledge.ranked
                for item in (unit, *unit_children(unit))
                if is_base64_image(content := item.get("content"))
            ])
        # Records read by id would put a repository's docs back ahead of its code.
        by_relevance = relevance_ordered_context() or reaches_repository
        renderer = KnowledgeRenderer(
            virtual_record_id_to_result,
            ref_mapper=ref_mapper,
            is_multimodal_llm=is_multimodal_llm,
            by_relevance=by_relevance,
            record_id_shortener=record_id_shortener,
            image_budget=image_budget,
            image_admission=image_admission,
        )

        def frame(selection: Selection) -> _ResultFrame:
            pm_shown, pm_hint = keyword_hint(selection)
            return _result_frame(
                state,
                selection,
                virtual_record_id_to_result,
                pm_shown,
                entity_notes=entity_notes,
                pm_hint=pm_hint,
                by_relevance=by_relevance,
                preamble=preamble,
                passage_cap=passage_cap,
                per_record=per_record,
                block_totals=block_totals,
                say_how_many=say_how_many,
            )

        # Everything else in the result is sized first, so the records are cut
        # here, least relevant first, rather than mid-record by the generic
        # tool-result cap. No await from here to the render: the selection is
        # measured against the shared ref mapper and image budget as they are now.
        block_totals: dict[int, int] = {}
        selection = Selection(ranked=knowledge.ranked)
        result_frame = frame(selection)
        for _ in range(_MAX_FIT_PASSES if knowledge.ranked else 0):
            selection = renderer.select(
                knowledge.ranked, result_max_chars - result_frame.chars - len(closing),
            )
            result_frame = frame(selection)
            if (selection.chars or 0) <= result_max_chars - result_frame.chars - len(closing):
                break
        else:
            if knowledge.ranked:
                logger_instance.warning(
                    "knowledgegraph__search: result still over %d chars after %d fits; "
                    "the tool-result cap will cut it",
                    result_max_chars, _MAX_FIT_PASSES,
                    # One block left: nothing more could be cut. Several: the text around them outgrew each cut.
                    extra={
                        "records_chars": selection.chars,
                        "frame_chars": result_frame.chars,
                        "outside_dates_chars": len(outside_dates_text),
                        "blocks_shown": len(selection.ranked),
                    },
                )
        rendered = renderer.render(selection)
        pm_shown, pm_hint = keyword_hint(selection)
        state["citation_ref_mapper"] = ref_mapper
        candidate_suffix = result_frame.candidate_suffix
        if candidate_suffix and record_id_shortener is not None:
            candidate_suffix = record_id_shortener.shorten_record_ids_in_text(candidate_suffix)

        # Only what was shown is accumulated: the citation pipeline, the fetch
        # plan and the retrieval trace all read these.
        final_results = rendered.ranked
        shown_records = result_frame.shown_records
        state["final_results"] = result_frame.final_results
        # Updated in place: a fetch running in the same turn writes into this
        # same dict, and replacing it would drop what that fetch added.
        live_virtual_map = state.get("virtual_record_id_to_result")
        if not isinstance(live_virtual_map, dict):
            live_virtual_map = state["virtual_record_id_to_result"] = {}
        merge_into_records_map(live_virtual_map, shown_records)
        state["tool_records"] = dedupe_append_tool_records(state.get("tool_records"), list(shown_records.values()))
        state["fetch_coverage"] = result_frame.coverage
        state["fetch_plan"] = result_frame.plan

        _note_provenance(state, final_results, shown_records, raw_pattern_records)
        remember_shown_results(state, [*final_results, *pm_shown], shown_records)
        note_search_neighbours(state, final_results, shown_records, hinted=pm_shown)
        remember_trail_groups(state, [*final_results, *pm_shown], shown_records)
        if targeted:
            remember_shown(state, final_results)
        text = (
            result_frame.summary
            + rendered.text
            + compose_result_tail(shown_records, candidate_suffix)
            + pm_hint
        )
        if unindexed:
            # After the content, in what the content leaves of the result size, and
            # not for a record the content already shows.
            _, content_record_ids = shown_ids(final_results, shown_records)
            by_name_only = [m for m in unindexed if m.record_id not in content_record_ids]
            block, shown_by_name = render_title_block(
                by_name_only, result_max_chars - len(text) - len(closing), record_id_shortener,
            )
            if shown_by_name:
                text += block
                _remember_by_name(shown_by_name)
        if pending:
            # A record re-indexing still shows its earlier content: only one the result does not show is pending.
            _, content_record_ids = shown_ids(final_results, shown_records)
            still_indexing = [record for record in pending if record["recordId"] not in content_record_ids]
            if still_indexing:
                remember_named(state, [record["recordId"] for record in still_indexing])
                text += f"\n\n{pending_lines(still_indexing)}"
        return tool_output(text + closing, rendered.images, state)

    except STORE_FAILURES as exc:
        # Every search would fail the same way, each after the store's read timeout: the turn fails now.
        raise RunAborted("The settings the search needs can't be read") from exc
    except Exception as exc:
        logger_instance = state.get("logger", logger) if state else logger
        logger_instance.error("knowledgegraph__search error: %s", error_text(exc), exc_info=True)
        return json.dumps({"status": "error", "message": f"Search error: {exc}"})
    finally:
        # No-op once awaited; stops the grep + LLM call when semantic search fails.
        await cancel_task_if_running(pattern_match_task)
        await cancel_task_if_running(outside_dates_task)
        await cancel_task_if_running(title_task)
