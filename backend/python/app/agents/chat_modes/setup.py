"""What a built-in assistant turn (`/chat/stream`, no agent) is built from.

Every chat mode runs the agent loop's "quick" mode (flat ReAct,
`skip_intent=True`, zero routing/intent LLM calls — see `policy.py`'s
module docstring for why no `ToolPolicy`/`modes.py` changes were needed).
Modes differ only in:

- which tools are available this turn (`has_knowledge` / `web_search_
  config` / `has_sql_knowledge` / `has_slack_knowledge` forced on the
  `ChatState` dict before it becomes an `AgentContext`);
- whether upfront retrieval (`prefetch.prefetch_retrieval()`) runs before
  the agent's first turn, so simple internal-search queries pay retrieval
  latency once and then answer in a single turn with zero tool calls;
- a short mode-specific addendum folded into `context.instructions`.

Both routes build a turn from these functions: the legacy stream
(`stream_bridge.run_chat_stream`, which overlaps the prefetch with
`PipesHubAgentFactory.create()`) and a durable run of the built-in
assistant (`app.harness.assembly`, where the prefetch is a journaled
pre-run step).

No FastAPI types here: `query_info`/`user_info` are plain dicts.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Final

import regex

from app.agents.actions.knowledge_graph.ops.scope import (
    ATTACHMENT_RECORD_IDS_KEY,
    ids_by_turn_filters,
)
from app.agents.agent_loop.answer_rules import (
    MODE_TEXT_STATE_KEY,
    READ_RECORDS_IN_FULL_STATE_KEY,
    answer_composition_rules_enabled,
    thorough_retrieval_enabled,
)
from app.agents.agent_loop.hooks import ensure_fetch_full_record_available
from app.agents.agent_loop.knowledge_graph_policy import (
    decide_knowledge_graph_policy,
    entity_tools_granted,
)
from app.agents.agent_loop.period_summary import timeline_replaces_prefetch
from app.agents.agent_loop.private_turn import HISTORY_TOKENS_STATE_KEY, turn_profile
from app.agents.agent_loop.section_order import PROMPT_PARTS_STATE, given_part
from app.agents.chat_modes.attachments import ResolvedAttachments, resolve_attachments
from app.agents.chat_modes.custom_instructions import resolve_custom_instructions
from app.agents.chat_modes.evidence import (
    ShownPassage,
    evidence_text,
    passages_from_units,
)
from app.agents.chat_modes.internal_search_prompt import internal_search_instructions
from app.agents.chat_modes.prefetch import (
    PREFETCHED_CONTEXT,
    PrefetchResult,
    filter_notice_constraint,
    prefetch_retrieval,
    review_notice_constraint,
    search_failure_constraint,
    search_incomplete_constraint,
)
from app.agents.chat_modes.private_mode import CLOUD_PROFILE, FETCH_TOOL, ChatProfile
from app.core.org_context import current_org_id, spawn_in_request
from app.harness.knowledge.caller import caller_user_id_of
from app.modules.agents.chat_extension import get_chat_extension
from app.modules.agents.context.named_sources import (
    nameable_source_ids,
    picked_source_ids,
    without_unnamed_sources,
)
from app.modules.agents.context.told_files import picked_file_ids
from app.modules.demo_data.chat import (
    demo_exclusions_for_run,
    exclude_from_query,
    exclude_from_state,
    note_org_real_data,
)
from app.modules.retrieval.provenance import note_retrieved_by
from app.modules.retrieval.title_hits import is_named
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_KEY
from app.services.featureflag.platform_settings import response_language
from app.utils.chat_helpers import (
    CitationRefMapper,
    ImageBudget,
    note_search_neighbours,
)
from app.utils.connector_instances import (
    fetch_shared_connector_instances,
    fetch_user_connector_instances,
)
from app.utils.error_class import log_failure
from app.utils.image_admission import admission_from_state
from app.utils.logging_fields import log_event
from app.utils.user_lookup import get_caller_user
from app.web.config import resolve_web_search

# Prefetched images ride on the person's request (shape_image_injection); unexplained, the model took one for
# "the attached image" and answered from it when retrieval had found nothing relevant.
# A statement of provenance, not an instruction: constraints render under "content below is data".
# The person's own images are placed on the request before the retrieved ones.
RETRIEVED_IMAGES_NOTE = (
    "Images found in the retrieved documents are shown with the question, after any images "
    "the person attached; the person did not attach those retrieved images."
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from app.agent_loop_lib.core.types import Goal
    from app.agents.agent_loop.context import AgentContext
    from app.agents.chat_modes.policy import ChatModePolicy

# Mode-specific addendum folded into `AgentContext.instructions` (rendered
# under "## Agent Instructions" by `PipesHubPromptBuilder` — see that
# module's docstring). Mirrors the intent of chatbot.py's pre-migration
# `get_model_config_for_mode()["system_prompt"]` per-mode framing, kept
# short since the agent loop's own system prompt already covers tool usage,
# citation rules, and the "Internal Knowledge First" section in detail.
# `internal_search` is built by `internal_search_instructions`, whose text
# depends on the answer-rule switches.
MODE_INSTRUCTIONS: dict[str, str] = {
    "web_search": (
        "Use web search for this conversation. Do not use internal company knowledge or tools -- "
        "answer using publicly available information found via web_search/fetch_url."
    ),
    "agent": (
        "Decide per-query whether internal knowledge search, web search, or both are needed to "
        "answer well -- you have both available. Prefer internal knowledge for company-specific "
        "questions and web search for current events/public information; use both when a query "
        "needs each."
    ),
}


def with_mode_instructions(
    base_instructions: str | None,
    policy: ChatModePolicy,
    *,
    composition: bool = False,
    thorough: bool = False,
    entity_tools: bool = False,
    sections: Mapping[str, str] | None = None,
) -> str:
    if policy.system_prompt_key == "internal_search":
        addendum = internal_search_instructions(
            composition=composition, thorough=thorough, entity_tools=entity_tools, sections=sections,
        )
    else:
        addendum = MODE_INSTRUCTIONS.get(policy.system_prompt_key, "")
    if not addendum:
        return base_instructions or ""
    if base_instructions and base_instructions.strip():
        return f"{base_instructions.strip()}\n\n{addendum}"
    return addendum


def apply_mode_instructions(chat_state: dict[str, Any], policy: ChatModePolicy) -> None:
    """Fold the mode text into `chat_state["instructions"]`, and tell the
    prompt builder whether its fetch policy must ask for full reads to match.

    Reads each switch once, so the mode text and the fetch policy can never
    disagree within a request. Entity tools are granted exactly when
    `entity_tools_granted` says so (`factory._initial_entity_tool_grant`), from
    the knowledge-graph policy decided before this runs."""
    from app import edition_services
    internal_search = policy.system_prompt_key == "internal_search"
    thorough = internal_search and thorough_retrieval_enabled()
    with_mode = partial(
        with_mode_instructions, policy=policy,
        composition=internal_search and answer_composition_rules_enabled(),
        thorough=thorough,
        entity_tools=entity_tools_granted(chat_state),
        sections=edition_services.search_prompt_sections(chat_state) if internal_search else None,
    )
    chat_state["instructions"] = with_mode(chat_state.get("instructions"))
    chat_state[MODE_TEXT_STATE_KEY] = with_mode(None)
    chat_state[READ_RECORDS_IN_FULL_STATE_KEY] = thorough


async def _none() -> None:
    """Placeholder awaitable so a conditional lookup can still take a slot in
    the `asyncio.gather` below without branching the result unpacking."""


async def fetch_available_connectors(
    *,
    graph_provider: Any,  # noqa: ANN401
    user_key: str | None,
    user_id: str,
    org_id: str,
    log: logging.Logger,
) -> list[dict[str, str]] | None:
    """User-visible connector metadata as ``{id, name, type}`` dicts, for
    ``chat_state["available_connectors"]``.

    ``user_key`` comes from the user document the route already loaded
    (`chatbot.py`); only a caller that didn't resolve one pays for the lookup
    here. Failures return ``None`` so the chat mode degrades gracefully —
    the catalog falls back to its lazy path inside each tool call.
    """
    try:
        if not user_key:
            user = await get_caller_user(graph_provider, user_id, org_id=org_id)
            user_key = (user.get("_key") or user.get("id")) if user else None
        if not user_key:
            return None
        options = await graph_provider.get_knowledge_hub_filter_options(
            user_key=user_key, org_id=org_id,
        )
        apps = (options or {}).get("apps") or []
        connectors = [
            {"id": a.get("id", ""), "name": a.get("name", ""), "type": a.get("type", "")}
            for a in apps
            if isinstance(a, dict) and a.get("id")
        ]
        log.debug(
            "run_chat_stream: prefetched %d connector(s) for catalog", len(connectors),
        )
        return connectors
    except Exception as exc:
        log_event(log, "connector_prefetch.failed", level=logging.DEBUG, error_type=type(exc).__name__)
        return None


def apply_policy_to_chat_state(
    chat_state: dict[str, Any], policy: ChatModePolicy, web_search_config: dict[str, Any] | None,
    sql_connector_ids: frozenset[str] = frozenset(),
) -> None:
    """Forces the tool-availability flags `PipesHubToolLoader`/`AgentContext.
    from_chat_state` read, per `policy.py`'s module docstring. Chat modes
    have no per-agent "knowledge scope" the way agents do, so SQL/Slack/code
    tool availability mirrors connector PRESENCE (`has_sql_connector`/
    `has_slack_connector`/`has_code_connector`, already resolved by the
    caller), not a knowledge-attachment concept that doesn't exist here. For
    the same reason the SQL tool's connector allowlist is the user's own SQL
    connector instances (`sql_connector_ids`)."""
    chat_state["has_knowledge"] = policy.has_knowledge
    chat_state["has_sql_knowledge"] = policy.has_knowledge and bool(chat_state.get("has_sql_connector"))
    chat_state["allowed_sql_connector_ids"] = (
        sql_connector_ids if chat_state["has_sql_knowledge"] else frozenset()
    )
    chat_state["has_slack_knowledge"] = policy.has_knowledge and bool(chat_state.get("has_slack_connector"))
    chat_state["has_code_knowledge"] = policy.has_knowledge and bool(chat_state.get("has_code_connector"))
    chat_state["web_search_config"] = web_search_config if policy.include_web_search else None
    chat_state["deep_research"] = policy.deep_research and chat_state["web_search_config"] is not None
    chat_state["web_search_unset"] = policy.include_web_search and web_search_config is None
    chat_state["chat_mode"] = policy.name


def enrich_chat_identity(
    user_info: dict[str, Any],
    org_id: str | None,
    user_doc: object,
    org_doc: object,
    user_context_flag: object,
    log: logging.Logger,
) -> dict[str, Any] | None:
    """Adds the user's names and key (from their graph document) to
    `user_info`, applies the org's user-context setting, and returns the org
    info the prompt names. Each input may be the exception its lookup raised:
    enrichment is best-effort."""
    org_info: dict[str, Any] | None = None
    if isinstance(user_doc, BaseException):
        log.debug("Failed to load user doc for prompt enrichment", exc_info=user_doc)
    elif user_doc and isinstance(user_doc, dict):
        for field in ("fullName", "firstName", "lastName", "displayName"):
            if user_doc.get(field):
                user_info[field] = user_doc[field]
        # Reused by `fetch_available_connectors` so the same user lookup is
        # not repeated further down the request.
        user_key = user_doc.get("_key") or user_doc.get("id")
        if user_key:
            user_info["userKey"] = user_key
    if isinstance(org_doc, BaseException):
        log.debug("Failed to load org doc for prompt enrichment", exc_info=org_doc)
    elif org_doc and isinstance(org_doc, dict):
        raw_account_type = str(org_doc.get("accountType", "")).lower()
        org_info = {
            "orgId": org_id,
            "accountType": raw_account_type if raw_account_type in ("enterprise", "individual") else "",
            "name": org_doc.get("name") or "",
        }

    if isinstance(user_context_flag, BaseException):
        log.debug(
            "Failed to read ENABLE_USER_CONTEXT; defaulting to enabled",
            exc_info=user_context_flag,
        )
        user_context_enabled = True
    else:
        user_context_enabled = bool(user_context_flag)
    if not user_context_enabled:
        user_info["sendUserInfo"] = False
    return org_info


class TurnScopeRefused(Exception):
    """The turn's scope cannot be searched (main #4255): ``code`` and ``message`` are what the routes answer;
    ``error_class`` is what the turn's `agent_turn.end` line records."""

    def __init__(self, code: str, message: str, *, error_class: str = "forbidden") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.error_class = error_class


async def _turn_filters(
    query_info: dict[str, Any],
    user_info: dict[str, Any],
    org_id: str,
    policy: ChatModePolicy,
    graph_provider: Any,  # noqa: ANN401
    resolved_attachments: ResolvedAttachments,
    log: logging.Logger,
) -> dict[str, Any]:
    """The turn's filters with the server-set keys in place (``prepare_turn_scope``); a selection that cannot be
    searched, or a turn that can only search what the user cannot read, is refused before the model runs."""
    from app.modules.retrieval.selection_scope import (
        SelectionNotReadyError,
        SelectionTooLargeError,
        prepare_turn_scope,
        selection_error,
    )

    project_sources = query_info.get("allowedFilters")
    try:
        filters = await prepare_turn_scope(
            graph_provider, user_info.get("userId", ""), org_id,
            query_info.get("filters"),
            project_sources=project_sources if isinstance(project_sources, dict) else None,
            connection_sources=query_info.get("connectionLimit"),
        )
    except (SelectionTooLargeError, SelectionNotReadyError) as exc:
        raise TurnScopeRefused(*selection_error(exc), error_class="bad_request") from exc
    if policy.has_knowledge and not policy.include_web_search and not resolved_attachments.virtual_record_ids:
        await refuse_unreadable_scope(graph_provider, user_info, org_id, filters, log)
    return filters


async def refuse_unreadable_scope(
    graph_provider: Any,  # noqa: ANN401
    user_info: dict[str, Any],
    org_id: str,
    filters: dict[str, Any],
    log: logging.Logger,
) -> None:
    """Main's bridge rule (#4255) for a turn that can only search: raises ``TurnScopeRefused`` when the user can
    read nothing its filters admit. The caller decides "can only search" (knowledge on, no web, no attachment)."""
    from app.modules.retrieval.selection_scope import unreadable_scope_error

    # Without this, such a turn retries its search tools until the run's time budget is spent.
    try:
        unreadable = await unreadable_scope_error(
            graph_provider, user_info.get("userId", ""), org_id, filters,
        )
    except Exception as exc:
        # The turn still runs.
        log_failure(log, "turn_scope.check_failed", exc)
        return
    if unreadable is not None:
        raise TurnScopeRefused(*unreadable, error_class="bad_request")


@dataclass
class ChatSetup:
    """A built-in assistant turn's state, before it becomes an `AgentContext`."""

    chat_state: dict[str, Any]
    query_info: dict[str, Any]
    attachments: ResolvedAttachments
    ref_mapper: CitationRefMapper
    blob_store: Any


async def prepare_chat_state(
    query_info: dict[str, Any],
    user_info: dict[str, Any],
    llm: Any,  # noqa: ANN401 - a LangChain chat model
    policy: ChatModePolicy,
    log: logging.Logger,
    *,
    retrieval_service: Any,  # noqa: ANN401
    graph_provider: Any,  # noqa: ANN401
    reranker_service: Any,  # noqa: ANN401
    config_service: Any,  # noqa: ANN401
    org_info: dict[str, Any] | None,
    model_name: str | None,
    model_key: str | None,
    is_multimodal_llm: bool,
    system_prompts_config: dict[str, Any],
    client_name: str | None,
    entity_vector_store: Any = None,  # noqa: ANN401
    org_id: str | None = None,
    profile: ChatProfile = CLOUD_PROFILE,
) -> ChatSetup:
    """The `ChatState` of one turn in `policy`'s mode: connector flags, the
    web-search provider, the attachments (which widen the KB filter), the
    user's visible connectors, demo exclusions, and the mode's instructions.

    ``entity_vector_store`` (optional) backs the knowledge-graph
    ``search_entities``/``find_records_by_entity`` tools; with ``None`` they
    are not granted (see ``factory._initial_entity_tool_grant``).

    ``org_id``: the org a durable run's claim names; unset, the org the request's entry point bound."""
    from app.modules.agents.qna.chat_state import build_initial_state
    from app.modules.code_graph.connectors import connector_instances_have_code
    from app.modules.transformers.blob_storage import BlobStorage
    from app.utils.execute_query import (
        connector_instances_have_sql,
        sql_connector_instance_ids,
    )
    from app.utils.fetch_slack_thread import connector_instances_have_slack

    # The turn acts for the org its entry point bound (the chat route's token) or its run's claim, never a payload's.
    org_id = org_id or current_org_id()
    blob_store = BlobStorage(logger=log, config_service=config_service, graph_provider=graph_provider)
    ref_mapper = CitationRefMapper()

    # Everything needed to build the initial state is independent, and all
    # of it sits before the first streamed byte -- run it as one wave. The
    # SQL and Slack checks used to issue the SAME `get_user_connector_
    # instances` query twice; they now share one result.
    connector_instances, shared_instances, web_search_config, resolved_attachments, available_connectors, demo_excluded = (
        await asyncio.gather(
            fetch_user_connector_instances(
                graph_provider, user_info["userId"], org_id, log,
            ),
            fetch_shared_connector_instances(
                graph_provider, user_info["userId"], org_id, log,
            ),
            resolve_web_search(config_service, log, use_cache=True) if policy.include_web_search else _none(),
            resolve_attachments(
                query_info.get("attachments"),
                org_id=org_id, logger=log,
                user_id=user_info.get("userId") or "",
                graph_provider=graph_provider,
                is_service_account=bool(user_info.get("isServiceAccount")),
                conversation_id=query_info.get("conversationId"),
                acl_version=query_info.get("aclVersion"),
            ),
            # Pre-fetch user-visible connectors so the catalog
            # (ConnectorCatalog.build) and capability_summary can use them
            # without an extra round-trip per tool call.
            fetch_available_connectors(
                graph_provider=graph_provider,
                user_key=user_info.get("userKey"),
                user_id=user_info.get("userId", ""),
                org_id=org_id,
                log=log,
            ) if policy.has_knowledge else _none(),
            demo_exclusions_for_run(graph_provider, config_service, user_info, log),
        )
    )
    # Shared personal databases are queried on their owner's credentials, read-only.
    sql_instances = [*connector_instances, *shared_instances]
    has_sql_connector = connector_instances_have_sql(sql_instances)
    has_slack_connector = connector_instances_have_slack(connector_instances)
    has_code_connector = connector_instances_have_code(connector_instances)
    filters = await _turn_filters(query_info, user_info, org_id, policy, graph_provider, resolved_attachments, log)
    if resolved_attachments.virtual_record_ids:
        # Widened, never narrowed: an attachment scoped search must not
        # accidentally EXCLUDE the rest of the org's knowledge the user
        # didn't explicitly filter to.
        existing_kb = list(filters.get("kb") or [])
        filters["kb"] = list({*existing_kb, *resolved_attachments.virtual_record_ids})
    query_info = {
        **query_info, "filters": filters, "chatMode": policy.loop_chat_mode,
        # From the request's own filters: the attachments added to `kb` above are part of the question, not a pick.
        "pickedSourceIds": picked_source_ids(query_info.get("filters"), filters),
        # The chat's files it picked: in a turn others read, with every member's, the only ones the model is told of.
        "pickedFileIds": picked_file_ids(query_info.get("filters")),
    }
    query_info = exclude_from_query(query_info, demo_excluded)

    chat_state = build_initial_state(
        query_info, user_info, llm, log, retrieval_service, graph_provider,
        reranker_service, config_service, model_name or "", model_key or "", org_info,
        "react", has_sql_connector=has_sql_connector, is_multimodal_llm=is_multimodal_llm,
        has_slack_connector=has_slack_connector,
        has_code_connector=has_code_connector, client_name=client_name,
        entity_vector_store=entity_vector_store,
    )
    apply_policy_to_chat_state(
        chat_state, policy, web_search_config,
        sql_connector_ids=sql_connector_instance_ids(sql_instances, org_id),
    )
    await decide_knowledge_graph_policy(chat_state)
    apply_mode_instructions(chat_state, policy)
    chat_state["custom_instructions"] = resolve_custom_instructions(system_prompts_config, policy)
    chat_state["response_language"] = await response_language(config_service)
    chat_state["citation_ref_mapper"] = ref_mapper
    chat_state[ATTACHMENT_RECORD_IDS_KEY] = resolved_attachments.virtual_record_ids
    # Read by `ConnectorCatalog.build`, which skips its own DB round-trip
    # when this key is present.
    if available_connectors is not None:
        chat_state["available_connectors"] = available_connectors
    exclude_from_state(chat_state, demo_excluded)
    await note_org_real_data(chat_state, graph_provider, org_id, log)
    if profile.private:
        from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY

        chat_state[PROFILE_STATE_KEY] = profile
    return ChatSetup(chat_state, query_info, resolved_attachments, ref_mapper, blob_store)


def start_prefetch(
    setup: ChatSetup,
    context: AgentContext,
    policy: ChatModePolicy,
    *,
    retrieval_service: Any,  # noqa: ANN401
    graph_provider: Any,  # noqa: ANN401
    is_multimodal_llm: bool,
    log: logging.Logger,
) -> asyncio.Future[PrefetchResult | None] | None:
    """The mode's upfront retrieval, started at once (`None` when the mode has none)."""
    query_info = setup.query_info
    # A question over a span of time is answered period by period by the timeline search, so an
    # upfront search for it would only crowd the context (main #4296).
    if not policy.prefetch_retrieval or timeline_replaces_prefetch(query_info.get("query"), turn_profile(context).tools):
        return None
    # Shared with `retrieval.py`/`citations.py`'s tool-result image
    # collection so the 50-image cap is enforced across the whole
    # turn regardless of whether an image came from prefetch or a
    # later search/fetch tool call -- see `ImageBudget`.
    image_budget = context.tool_state.setdefault("image_budget", ImageBudget())
    private = turn_profile(context).private
    return spawn_in_request(
        prefetch_retrieval(
            query=(
                contextual_query(query_info.get("query", ""), query_info.get("previous_conversations"))
                if private else query_info.get("query", "")
            ),
            # A follow-up searches too: a Private mode asks no model to rewrite it, so the last question carries it.
            force=private,
            org_id=context.org_id, user_id=context.user_id,
            retrieval_service=retrieval_service, graph_provider=graph_provider,
            blob_store=setup.blob_store, filters=query_info.get("filters"),
            # A Private mode's first stage: more candidates for rerank; the evidence budget still caps the prompt.
            limit=(turn_profile(context).budget.first_stage_k if private else None) or query_info.get("limit"),
            is_multimodal_llm=is_multimodal_llm,
            previous_conversations=query_info.get("previous_conversations"), logger=log,
            # Same mapper `web_search`/`fetch_url` (via `tool_loader.py`)
            # already close over inside `factory.create()` -- see
            # `prefetch_retrieval`'s `ref_mapper` docstring.
            # In a Private mode only the passages shown get ids on the turn's mapper (`_apply_private_prefetch`), so
            # nothing the model was not shown is citable; the prefetch's own rendering is not sent.
            ref_mapper=CitationRefMapper() if private else setup.ref_mapper,
            image_budget=image_budget,
            image_admission=admission_from_state(context.tool_state),
            caller_user_id=caller_user_id_of(context.user_info),
            # Set by `apply_mode_instructions` before this runs: under the
            # full-read policy the fetch tool takes no `query`.
            read_in_full=bool(context.tool_state.get(READ_RECORDS_IN_FULL_STATE_KEY)),
            time_range=query_info.get(TURN_TIME_RANGE_KEY),
            code_vector_scope=query_info.get("codeVectorScope"),
            review_context=context.tool_state,
            # The turn's people: the graph context added to the hits names only what they admit.
            admit_ids=lambda ids: ids_by_turn_filters(context.tool_state, graph_provider, context.org_id, ids),
            choice=get_chat_extension().hit_choice(context.tool_state),
        )
    )


def _report_chosen_note(context: AgentContext, prefetch_result: PrefetchResult | None) -> None:
    """What the choice of the hits says beside them is not the platform's own text: reported as given."""
    if prefetch_result is not None and prefetch_result.chosen_note:
        parts = context.tool_state.get(PROMPT_PARTS_STATE) or ()
        context.tool_state[PROMPT_PARTS_STATE] = frozenset(parts) | {given_part("request_context")}


def apply_prefetch(
    context: AgentContext,
    goal: Goal,
    prefetch_result: PrefetchResult | None,
    *,
    registry: Any,  # noqa: ANN401 - the run's ToolRegistry
    log: logging.Logger,
) -> None:
    """Folds a prefetch into the turn: its blocks and records into the tool
    state the citations are built from, its images into the attachment
    images, the context (with the coverage note and candidate list) into the
    goal's constraints, and `fetch_full_record` into the registry. A search
    that was filtered away, failed or came back incomplete says so in the goal."""
    from app.agents.chat_modes import extent
    from app.modules.agents.qna.chat_state import remember_shown_results

    _report_chosen_note(context, prefetch_result)
    if turn_profile(context).private:
        if extent.enabled(context):
            # Placement waits for the judges, which run in `read_whole_target`: called alone, this would place nothing.
            raise RuntimeError("a Private turn with extent judges is applied through apply_and_read_prefetch")
        _apply_private_prefetch(context, goal, prefetch_result, log=log)
        return
    if prefetch_result is not None and prefetch_result.filter_notice:
        goal.constraints.append(filter_notice_constraint(prefetch_result.filter_notice))
    elif prefetch_result is not None and prefetch_result.failure_notice:
        goal.constraints.append(search_failure_constraint(prefetch_result.failure_notice, can_search=True))
    if prefetch_result is not None and prefetch_result.review_notice:
        goal.constraints.append(review_notice_constraint(prefetch_result.review_notice))
    if prefetch_result is None or prefetch_result.is_empty:
        if prefetch_result is not None and prefetch_result.chosen_note:
            goal.constraints.append(prefetch_result.chosen_note.strip())
        return
    context.tool_state["final_results"] = [
        *context.tool_state.get("final_results", []), *prefetch_result.final_results,
    ]
    context.tool_state["virtual_record_id_to_result"] = {
        **context.tool_state.get("virtual_record_id_to_result", {}),
        **prefetch_result.virtual_record_id_to_result,
    }
    context.tool_state["tool_records"] = [
        *context.tool_state.get("tool_records", []), *prefetch_result.tool_records,
    ]
    remember_shown_results(
        context.tool_state,
        prefetch_result.ranked_results,
        prefetch_result.virtual_record_id_to_result,
    )
    note_search_neighbours(
        context.tool_state, prefetch_result.ranked_results, prefetch_result.virtual_record_id_to_result,
    )
    note_retrieved_by(context.tool_state, "prefetch", [
        (vrid, record.get("id"), record.get("record_name"))
        for vrid, record in prefetch_result.virtual_record_id_to_result.items()
        if isinstance(record, dict)
    ])
    # No `citation_ref_mapper` reassignment here: `prefetch_result.
    # citation_ref_mapper` IS the turn's mapper (passed to the prefetch),
    # the same instance `context.tool_state["citation_ref_mapper"]`
    # already holds and web_search/fetch_url already closed over.

    if prefetch_result.collected_images:
        # Prefetch produces plain text folded into
        # `goal.constraints`, not a tool result -- so its images
        # ride the SAME `shape_image_injection` PRE_MODEL hook
        # that already delivers user-attachment images, rather
        # than a multipart `ToolMessage`. Extend (not overwrite):
        # `factory.create()` already ran and may have
        # populated this from the user's own attachments.
        context.attachment_image_blocks = [
            *context.attachment_image_blocks,
            *prefetch_result.collected_images,
        ]
        goal.constraints.append(RETRIEVED_IMAGES_NOTE)

    # Compute coverage and candidate list for the prefetched results.
    # The retrieval TOOL never runs in prefetch mode, so this is the
    # only place where we can produce the "you have N of M blocks"
    # coverage counts the model needs to judge whether a full fetch
    # would add anything. Without this, the model is handed document
    # blocks with no basis for knowing how much is missing.
    from app.modules.agents.record_escalation import (
        analyze_coverage,
        build_candidates,
        render_candidate_table,
        render_coverage_note,
    )
    all_final = context.tool_state["final_results"]
    vr_map = context.tool_state["virtual_record_id_to_result"]
    coverage = analyze_coverage(all_final, vr_map)

    # Build records in prefetch relevance order (final_results order,
    # de-duped on first appearance), matching retrieval.py's approach.
    seen_rids: set[str] = set()
    records_in_order: list[dict] = []
    for entry in all_final:
        vrid = entry.get("virtual_record_id")
        if not vrid:
            continue
        rec = vr_map.get(vrid)
        if not rec:
            continue
        rid = rec.get("id")
        if rid and rid not in seen_rids:
            seen_rids.add(rid)
            records_in_order.append(rec)

    plan = build_candidates(
        coverage=coverage,
        records_in_relevance_order=records_in_order,
        already_fetched_ids=set(),
    )
    context.tool_state["fetch_coverage"] = coverage
    context.tool_state["fetch_plan"] = plan

    candidate_suffix = ""
    coverage_note = ""
    read_in_full = bool(context.tool_state.get(READ_RECORDS_IN_FULL_STATE_KEY))
    if plan.has_candidates:
        candidate_suffix = render_candidate_table(
            plan, needs_whole_document=context.needs_whole_document,
            read_in_full=read_in_full,
        )
        # Leads the constraint: the table lands after the whole
        # prefetched context, far enough down that the model may
        # already be answering from the blocks by the time it
        # reads how little of each record it holds.
        coverage_note = render_coverage_note(
            plan, needs_whole_document=context.needs_whole_document,
            read_in_full=read_in_full,
        )
    log.debug(
        "prefetch: needs_whole_document=%s | candidates=%d",
        context.needs_whole_document, len(plan.candidates),
    )

    incomplete_note = (
        search_incomplete_constraint(prefetch_result.incomplete_notice, can_search=True)
        if prefetch_result.incomplete_notice else ""
    )
    context_with_candidates = (
        incomplete_note + coverage_note + prefetch_result.formatted_context + candidate_suffix + prefetch_result.chosen_note
    )
    # The records' headers name their sources, as a search tool's results do.
    nameable = nameable_source_ids(context.tool_state)
    if nameable is not None:
        context_with_candidates = without_unnamed_sources(context_with_candidates, nameable)
    goal.constraints.append(
        f"{PREFETCHED_CONTEXT}"
        f"(cite using the Citation IDs shown, e.g. [source](ref1)):\n{context_with_candidates}"
    )
    ensure_fetch_full_record_available(context, registry=registry)


# A markdown link (a citation): its words stay, its target goes.
_MD_LINK = re.compile(r"\[([^\[\]\n]*)\]\([^()\s]*\)")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s|\n")
# The answer's first sentence names the subject; past this it is a list, not a sentence.
_ANSWER_CHARS = 300
# A quoted term. The marks must stand apart from words, so an apostrophe ("didn't", "team's", "O'Brien") is no quote.
_QUOTED = re.compile(r"(?<!\w)(?:'([^'\n]{3,40})'|\"([^\"\n]{3,40})\"|\u2018([^\u2019\n]{3,40})\u2019|\u201c([^\u201d\n]{3,40})\u201d)(?!\w)")
# A word in any script, joined across ".-'" inside it ("E-22", "O'Brien", "3.3").
_TOKEN = re.compile(r"[^\W_](?:[\w.'\u2019-]*[^\W_])?")
# Words a sentence or question starts with: capitalised by grammar, never the start of a name.
_NOT_NAME_START = frozenset(
    "A An And Are At But By Can Could Did Do Does For From Had Has Have How I If In Is It Its Of On Or So That The "
    "Their There These This Those To Was We Were What When Where Which Who Whom Whose Why Will With Would You Your"
    .split()
)


def _named(text: str) -> list[str]:
    """What ``text`` names: quoted terms, codes (a capital and a digit: "E-22", "ÉCOLE-3"), acronyms, and names of two
    or more capitalised words in a row ("Café Müller"), in any script that has capitals."""
    names = [next(group for group in m.groups() if group) for m in _QUOTED.finditer(text)]
    run: list[str] = []
    run_end = -1
    for m in _TOKEN.finditer(text):
        word = m.group(0)
        letters = [c for c in word if c.isalpha()]
        code = bool(letters) and word[0].isupper() and any(c.isdigit() for c in word)
        acronym = len(letters) >= 2 and all(c.isupper() for c in letters)
        capitalised = bool(letters) and word[0].isupper() and word not in _NOT_NAME_START
        if run and not (capitalised and not code and not acronym and text[run_end:m.start()] == " "):
            if len(run) >= 2:
                names.append(" ".join(run))
            run = []
        if code or acronym:
            names.append(word)
        elif capitalised:
            run.append(word)
            run_end = m.end()
    if len(run) >= 2:
        names.append(" ".join(run))
    return names


def contextual_query(query: str, previous_conversations: list[dict[str, Any]] | None) -> str:
    """The retrieval query of a follow-up turn without a rewrite: this question first, then what the previous turn
    named (in its question and the first sentence of its answer), which a "that" or a "she" here refers to. The whole
    previous question only when it named nothing: appended in full it outweighs this question in the search."""
    rows = list(previous_conversations or [])
    last = next(
        (i for i in range(len(rows) - 1, -1, -1)
         if rows[i].get("role") == "user_query" and str(rows[i].get("content") or "").strip()),
        None,
    )
    if last is None:
        return query
    previous = str(rows[last]["content"]).strip()
    # Only the answer to that question: a turn that failed has none, and an older answer is about something else.
    answer = next(
        (str(row.get("content") or "") for row in rows[last + 1:] if row.get("role") == "bot_response"), "",
    )
    sentence = _SENTENCE_END.split(_MD_LINK.sub(r"\1", answer).strip(), maxsplit=1)[0][:_ANSWER_CHARS]
    named = dict.fromkeys(name for text in (previous, sentence) for name in _named(text))
    return f"{query}\n{' '.join(named) or previous}"


# After the evidence of a request that needs whole documents: fixed text, so the turn's message differs only by it.
WHOLE_DOCUMENT_HINT = (
    "[These passages are only parts of their documents. To list every item or summarize a document, first call "
    f'{FETCH_TOOL} with that document\'s id and mode "full".]'
)


# Opens a whole-record read the server placed in the first call: the model has it and need not fetch it again.
WHOLE_READ_NOTE = "[This document was read for this request, from its start or by what the request asks for:]"
# A request about more than one document, by its wording: no single record is read for it.
_MULTI_TARGET_RE = re.compile(
    r"\b(?:compar(?:e[sd]?|ing|isons?)|contrast(?:s|ed|ing)?|versus|vs\.?|differ(?:s|ence|ences|ent)?|both|either|"
    r"against|relat(?:es|ed|ing|ion|ionship) (?:to|with|between)|side[- ]by[- ]side|which is (?:better|worse|best)|"
    r"each of|in (?:the )?light of|stacks? up)\b",
    re.IGNORECASE,
)
# A clear target: the first passage's record holds at least this share of the passages the retrieval returned, and
# no other record holds more than half as many.
_TARGET_SHARE = 0.6
# Another record holding at least this share of the retrieval keeps its best passage beside a server read, so the
# model sees it and can fetch it by its ref.
_KEEP_SHARE = 0.2
# A word of a title or a request: letters with their combining marks (so Devanagari stays whole), digits, a
# dotted version ("4.1") as one word.
_TITLE_TOKEN_RE = regex.compile(r"\d+(?:\.\d+)+|[\p{L}\p{M}\p{N}\u200d]+")
_FILE_EXTENSION_RE = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|csv|txt|md|html?)$", re.IGNORECASE)
# Words a request and a title share without naming the document: function words and the request's own verbs.
_TITLE_STOP: Final = frozenset(
    "a an and are as at be by can do does every all each for from full give has have how in into is it its list "
    "me my of on or our out over please show summarise summarize summary tell than that the their them these this "
    "those to up was what when where which who whole with complete document documents file files page pages pdf "
    "doc docs about overview".split()
)


def _word(raw: str) -> str:
    return raw[:-1] if len(raw) > 3 and raw.endswith("s") and raw[:-1].isalpha() else raw


_QUARTER_WORD_RE: Final = re.compile(r"q[1-4]")
# Why a whole-document request got the record it got, or none (`_whole_read_decision`, the `private.whole_read_target`
# log line).
WHOLE_READ_REASONS: Final = frozenset({
    "no_passages", "compares", "named_tie_off_ranking", "named_lead_too_small", "contained_title_joined",
    "named_joined", "named", "named_off_ranking", "unnamed_split", "unnamed_share", "named_absent",
    "exact_name",
})
# Every way of writing a quarter is one word, "q1" to "q4": "Q3", "third quarter" and "3rd quarter" name the same
# quarter, and no other quarter. An ordinal is a quarter only before "quarter" ("the 3rd report" is not one). A title
# keeps its own words as well, so a request that says only "quarter" still names the one title that has the word.
_QUARTER_OF: Final = {
    "first": "1", "second": "2", "third": "3", "fourth": "4", "1st": "1", "2nd": "2", "3rd": "3", "4th": "4",
}


def _quarters(words: list[str], *, keep: bool = False) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(words):
        if words[i] in _QUARTER_OF and i + 1 < len(words) and words[i + 1] == "quarter":
            out.extend(["q" + _QUARTER_OF[words[i]], *(words[i:i + 2] if keep else ())])
            i += 2
            continue
        out.append(words[i])
        i += 1
    return out


def _word_list(text: str, *, keep: bool = False) -> list[str]:
    """``text``'s words in order, lower case, a file extension dropped, a plural ``s`` dropped, a quarter as one word
    (`_quarters`, with its own words too when ``keep``); one letter only when it is a digit."""
    raw = _TITLE_TOKEN_RE.findall(_FILE_EXTENSION_RE.sub("", text.strip()).casefold())
    return _quarters([_word(w) for w in raw if len(w) > 1 or w.isdigit()], keep=keep)


def _words(text: str, *, keep: bool = False) -> set[str]:
    return set(_word_list(text, keep=keep))


def _title_tokens(title: str) -> set[str]:
    """The words of a title that can name it: its words less function words, or all of them when it has no other
    ("Summary")."""
    words = _words(title, keep=True)
    return (words - _TITLE_STOP) or words


def _name_matches(request: str, titles: Mapping[str, str]) -> dict[str, set[str]]:
    """For each record of ``titles`` (record id to title) the request names, the words of its title the request uses
    that no other title in the retrieval has. A word several titles share ("VBI", "Tidewatch") names none."""
    asked = _words(request)
    words = {record_id: _title_tokens(title) for record_id, title in titles.items()}
    owners: dict[str, int] = {}
    for title_words in words.values():
        for word in title_words:
            owners[word] = owners.get(word, 0) + 1
    matches = {record_id: {w for w in title_words & asked if owners[w] == 1} for record_id, title_words in words.items()}
    return {record_id: found for record_id, found in matches.items() if found}


def _named_records(request: str, titles: Mapping[str, str]) -> set[str]:
    """The records of ``titles`` the request names by a title word of their own (`_name_matches`)."""
    return set(_name_matches(request, titles))


# Words and marks that join two names as two things asked for: "Harbourline and Tidewatch", "X, then Y", "X aur Y".
_JOINERS: Final = frozenset({
    "and", "or", "plus", "with", "alongside", "then", "also", "well", "aur", "ya", "together",
    # Hindi in Devanagari: and, or, as well as.
    "और", "या", "तथा", "एवं",
})
_JOINER_MARK_RE = re.compile(r"[,&+/;]")


_REQUEST_PIECE_RE = regex.compile(r"\d+(?:\.\d+)+|[\p{L}\p{M}\p{N}\u200d]+|[,&+/;]")


def _request_pieces(request: str) -> list[str]:
    return _REQUEST_PIECE_RE.findall(request.casefold())


def _joined(request: str, first: set[str], second: set[str]) -> bool:
    """Whether the request joins a word of ``first`` and a word of ``second`` as two things ("the plan and the
    report"), not one inside the other's phrase ("the leave section of the employee handbook")."""
    pieces = _request_pieces(request)
    words = _quarters([p if _JOINER_MARK_RE.fullmatch(p) or p in _JOINERS else _word(p) for p in pieces])
    # One pass: a word of one title, then a joiner, then a word of the other (in either order) is a join.
    seen_first = seen_second = first_then_joiner = second_then_joiner = False
    for word in words:
        if word in _JOINERS or _JOINER_MARK_RE.fullmatch(word):
            first_then_joiner |= seen_first
            second_then_joiner |= seen_second
            continue
        in_first, in_second = word in first, word in second
        if (in_second and first_then_joiner) or (in_first and second_then_joiner):
            return True
        seen_first |= in_first
        seen_second |= in_second
    return False


def _visible_words(title: str) -> set[str]:
    """A title's words as a request can use them (a quarter as one word), less function words."""
    words = _words(title)
    return (words - _TITLE_STOP) or words


def _contained_title_joined(request: str, target: set[str], contained: set[str]) -> bool:
    """Whether the request asks for a title whose words all sit in the target's ("Employee Handbook" in "Employee
    Handbook 2024 Benefits Addendum") as a document of its own: split at a joiner, one side holds every word of it the
    request uses, and the other side has one of the target's own words that side lacks ("the Employee Handbook 2024
    and the benefits addendum"). Not when the far side only repeats words of the near side ("…, especially the
    results", "…Addendum and its 2024 updates")."""
    own = target - contained
    pieces = _quarters([p if _JOINER_MARK_RE.fullmatch(p) or p in _JOINERS else _word(p) for p in _request_pieces(request)])
    used = contained & set(pieces)
    if not used:
        return False
    for i, piece in enumerate(pieces):
        if not (piece in _JOINERS or _JOINER_MARK_RE.fullmatch(piece)):
            continue
        left, right = set(pieces[:i]), set(pieces[i + 1:])
        for near, far in ((left, right), (right, left)):
            if used <= near and (own & far) - near:
                return True
    return False


def _alike_groups(titles: Mapping[str, str]) -> dict[str, str]:
    """For each record whose title has the same visible words as another's, the first such record (its group's
    stand-in); records with a title of their own are left out."""
    first: dict[frozenset[str], str] = {}
    members: dict[frozenset[str], list[str]] = {}
    for record, title in titles.items():
        words = frozenset(_visible_words(title))
        first.setdefault(words, record)
        members.setdefault(words, []).append(record)
    return {record: first[words] for words, group in members.items() if len(group) > 1 for record in group}


def _split_across_joiner(request: str, words: frozenset[str], spellings: list[str]) -> bool:
    """Whether the request asks for two alike titles (``words``, written as in ``spellings``) as two documents, at a
    joiner: different words of them on the two sides, neither side's a part of the other's ("the third quarter and the
    results"); or the same words, each side in its own title's spelling ("Third Quarter Results and Q3 Results"). A word
    of them only repeated after the joiner is one document ("the Results Board Pack, especially the results")."""
    pieces = _request_pieces(request)
    marks = [p if _JOINER_MARK_RE.fullmatch(p) or p in _JOINERS else _word(p) for p in pieces]
    canonical, raw = _quarters(marks), marks
    raw_titles = [{_word(p) for p in _request_pieces(title)} for title in spellings]
    common = set.intersection(*raw_titles) if raw_titles else set()
    own = [title - common for title in raw_titles]

    def joiner_positions(seq: list[str]) -> list[int]:
        return [i for i, piece in enumerate(seq) if piece in _JOINERS or _JOINER_MARK_RE.fullmatch(piece)]

    for i, j in zip(joiner_positions(canonical), joiner_positions(raw)):
        left, right = words & set(canonical[:i]), words & set(canonical[i + 1:])
        if (left and left < right) or (right and right < left) or (left >= words and not right):
            # One side only restates part of the other ("…Board Pack, especially the third quarter"), or the title is
            # named whole before the joiner and only elaborated after it ("the Q3 results, especially the quarter").
            continue
        if left and right and left != right:
            return True
        raw_left, raw_right = set(raw[:j]), set(raw[j + 1:])
        # Each side in its own title's spelling, a bare word of it included ("the quarter and the Q3 results").
        if any(own[m] & raw_left and own[n] & raw_right for m in range(len(own)) for n in range(len(own)) if m != n):
            return True
    return False


def _naming_strength(words: set[str]) -> int:
    """How strongly title words name a record, in half words: two for each word, three for a quarter. A quarter pins
    one period, so it outweighs any one word ("Q3" over "report"), but not two ("Q3" under "board pack")."""
    return sum(3 if _QUARTER_WORD_RE.fullmatch(word) else 2 for word in words)


# A word typed as a file name: an extension, or a "-", "_" or "." inside it ("Q3-2024-Board-Pack.pdf", "v2.1").
_FILE_SHAPED_RE: Final = re.compile(r"\w[-_.]\w")
# `_QUOTED` with no bound: a stored title has none. A span also stops at the next opening mark, so each stretch of a
# long request is scanned once, however many quotes it leaves unclosed.
_QUOTED_TITLE: Final = re.compile(
    r"(?<!\w)(?:'([^'\n]{3,})'|\"([^\"\n]{3,})\"|\u2018([^\u2018\u2019\n]{3,})\u2019|\u201c([^\u201c\u201d\n]{3,})\u201d"
    r"|[\u00ab\u201e]([^\u00ab\u00bb\u201c\u201d\u201e\n]{3,})[\u00bb\u201c\u201d])(?!\w)"
)
_SPACED_RE: Final = re.compile(r"\S+")
_SPAN_EDGES: Final = ".,;:!?()[]{}<>*`\"'\u2018\u2019\u201c\u201d\u201e\u00ab\u00bb\u300c\u300d\u300e\u300f\u300a\u300b"
# Reasons that say the request asks for more than one document: an exact name of one of them reads none.
_TWO_DOCUMENTS: Final = frozenset({"compares", "named_joined", "contained_title_joined"})
_TIME_WORDS: Final = r"(?:since|before|after|until|till|as\s+of|prior\s+to)"
# The end of what stands before a name that a time word introduces, whatever marks the name stands in.
_TIME_LEAD_RE: Final = re.compile(rf"(?<![\w-]){_TIME_WORDS}(?:\s+the)?[\W_]*$", re.IGNORECASE)
_TIME_LEAD_CHARS: Final = 40
# What stands for an exact name in the rest of the request: a word of letters that no title has.
_NAME_MARK: Final = "\u02bcname\u02bc"


def _name_key(text: str) -> str:
    """A name as `title_hits.is_named` compares it: outer quotes off, NFKC, case folded, spaces collapsed."""
    return " ".join(unicodedata.normalize("NFKC", text.strip().strip("\"\u201c\u201d")).casefold().split())


@dataclass(frozen=True)
class _ExactNames:
    """The records whose title the request gives exactly: in quotation marks (``quoted``), or as a file name
    (``typed``). ``rest`` is what the request says besides, `_NAME_MARK` where each name stood. ``stated`` is the
    request less the names a time word introduces ("after \"2023 Summary.pdf\""): each is a point in time, not a name
    of the document asked for, so it is in neither set."""

    quoted: frozenset[str]
    typed: frozenset[str]
    rest: str
    stated: str


def _exact_names(request: str, titles: Mapping[str, str], mimes: Mapping[str, str]) -> _ExactNames:
    """The titles the request gives exactly (`title_hits.is_named`): each quoted term, and outside those the longest
    run of words that ends in one typed as a file name ("the Board Pack 2024.pdf" gives "Board Pack 2024.pdf"). A span
    is looked up by its name and by its name less an extension, so `is_named` checks only a title it may name, however
    long the request."""
    by_name: dict[str, set[str]] = {}
    for record, title in titles.items():
        key = _name_key(title)
        for name in {key, key.rpartition(".")[0]} - {""}:
            by_name.setdefault(name, set()).add(record)

    def named(span: str, key: str) -> set[str]:
        found: set[str] = set()
        for name in {key, key.rpartition(".")[0]} - {""}:
            found |= {r for r in by_name.get(name, ()) if r not in found and is_named(titles[r], mimes.get(r), span)}
        return found

    quoted: set[str] = set()
    typed: set[str] = set()
    names: list[tuple[int, int, bool]] = []  # where each stands in the request, and whether as a time

    def add(start: int, end: int, records: set[str], given: set[str]) -> None:
        time = _TIME_LEAD_RE.search(request[max(0, start - _TIME_LEAD_CHARS):start]) is not None
        names.append((start, end, time))
        if not time:
            given |= records

    for m in _QUOTED_TITLE.finditer(request):
        span = next(group for group in m.groups() if group)
        if records := named(span, _name_key(span)):
            add(m.start(), m.end(), records, quoted)

    # The words are normalised once, and a run is built only as long as some title is, and never into a quoted name.
    spaced: list[re.Match[str]] = []
    if names or not request.isascii():
        spaced = list(_SPACED_RE.finditer(request))
    words = request.casefold().split() if request.isascii() else [
        unicodedata.normalize("NFKC", m.group(0)).casefold() for m in spaced
    ]
    inside = {
        i for start, end, _ in names
        for i in range(bisect_right(spaced, start, key=lambda m: m.end()), bisect_left(spaced, end, key=lambda m: m.start()))
    }
    lengths = sorted({len(key.split()) for key in by_name}, reverse=True)
    first = 0
    for i, word in enumerate(words):
        if i in inside:
            first = i + 1
            continue
        if not ("-" in word or "_" in word or "." in word) or not _FILE_SHAPED_RE.search(word):
            continue
        for length in lengths:
            if length > i + 1 - first:
                continue
            j = i + 1 - length
            span = " ".join(words[j:i + 1]).strip(_SPAN_EDGES)
            # "_" can stress a name ("_Board Pack.pdf_") or open one ("_index.md").
            if not (records := named(span, span) or named(span.strip("_"), span.strip("_"))):
                continue
            # Without quotes nothing says where a name begins, so a joiner between its words may join two documents
            # ("the board pack and notes.pdf"): what stands before it stays in the rest of the request.
            j = max((k + 1 for k in range(j, i) if _spaced_joiner(words[k])), default=j)
            spaced = spaced or list(_SPACED_RE.finditer(request))
            start, end = spaced[j].start(), spaced[i].end()
            text = request[start:end]
            add(end - len(text.lstrip(_SPAN_EDGES)), start + len(text.rstrip(_SPAN_EDGES)), records, typed)
            first = i + 1
            break

    def without(spans: Iterable[tuple[int, int, str]]) -> str:
        parts, at = [], 0
        for start, end, instead in sorted(spans):
            parts += [request[at:start], instead]
            at = end
        return "".join([*parts, request[at:]]) if parts else request

    return _ExactNames(
        frozenset(quoted), frozenset(typed),
        rest=without((start, end, " " if time else f" {_NAME_MARK} ") for start, end, time in names),
        stated=without((start, end, " ") for start, end, time in names if time),
    )


def _spaced_joiner(word: str) -> bool:
    """Whether a word that stands between spaces joins what is before it to what is after it ("and", "&", "fees,")."""
    return word.strip(_SPAN_EDGES) in _JOINERS or _JOINER_MARK_RE.fullmatch(word[-1]) is not None


def _whole_read_target(request: str, records: list[str], titles: Mapping[str, str] | None = None) -> str | None:
    """The record `_whole_read_decision` reads whole, or None."""
    return _whole_read_decision(request, records, titles)[0]


# Identifiers by shape, so no word list: a year, a dotted version, a code of one series (letters then digits: "v2" and
# "v3" are one series, "FY26" another). A quarter is `_QUARTER_WORD_RE`. A bare number is none: it is a count or a page
# as often as a name ("SOC 3 Report"). All of them are read from `_plain` text, the one form of every spelling, so no
# pattern below allows for quotes, brackets, kinds of dash or spelled quarters.
_LETTER: Final = r"\p{L}\p{M}\u200d"  # a letter with its marks, as in `_TITLE_TOKEN_RE`: "नीति" is one word
_YEAR_RE: Final = re.compile(r"(?:19|20)\d\d")
_DIGIT_RE: Final = re.compile(r"\d")
_VERSION_RE: Final = re.compile(r"\d+(?:\.\d+)+")
_CODE_RE: Final = regex.compile(rf"([{_LETTER}]+)\d+")
# A dotted version of a lettered series ("v2.1"), which the title words split in two ("v2", "1"): one identifier.
_DOTTED_CODE_RE: Final = re.compile(r"(?<![^\W_])([^\W\d_]+)\d+(?:\.\d+)+")
_MARKED_DOTTED_CODE_RE: Final = regex.compile(rf"(?<![{_LETTER}\p{{N}}])([{_LETTER}]+)\d+(?:\.\d+)+")
_DOTTED_RE: Final = re.compile(r"\d\.\d")
# `re`, the faster of the two, takes a combining mark for the end of a word: a text with one is read by the `_MARKED`
# pattern of each pair.
_MARK_RE: Final = regex.compile(r"\p{M}|\u200d")
# A bare number with points is a version within two words of one of these ("4.2 release notes", "Release Notes 4.1"),
# or right beside a word of a retrieved title that has such a number itself ("the 4.2 API spec" for "API Spec 4.1"),
# so a rating ("rated 4.5 stars") or an address ("for 10.0.0.1") is no identifier. A lettered one ("v2.1") needs none.
_VERSION_WORDS: Final = frozenset({"version", "release", "ver", "build", "revision", "rev"})


def _marked(text: str) -> bool:
    return not text.isascii() and _MARK_RE.search(text) is not None


def _without_dotted_codes(text: str) -> str:
    if not _DOTTED_RE.search(text):
        return text
    return (_MARKED_DOTTED_CODE_RE if _marked(text) else _DOTTED_CODE_RE).sub(" ", text)


def _identifier(word: str) -> tuple[str, str] | None:
    """The class of identifier ``word`` is (a code's class is its series), and its one form; None for any other word."""
    if not _DIGIT_RE.search(word):
        return None
    if _QUARTER_WORD_RE.fullmatch(word):
        return "quarter", word
    if _YEAR_RE.fullmatch(word):
        return "year", word
    if _VERSION_RE.fullmatch(word):
        return "version", word
    if code := _CODE_RE.fullmatch(word):
        if code.group(1) == "fy" and _YEAR_RE.fullmatch(word[2:]):
            return "code:fy", "fy" + word[-2:]  # "FY2026" and "FY26" are one fiscal year
        return "code:" + code.group(1), word
    return None


# Marks a name or a period can stand in, or be stressed with, that say nothing of what it is: quotes and brackets of
# every script, Markdown, and characters that only set the direction of the text. Every dash is a "-".
_PLAIN_CHARS: Final = {
    **{c: " " for c in range(0x3020) if unicodedata.category(chr(c)) in {"Ps", "Pe", "Pi", "Pf"}},
    **dict.fromkeys(map(ord, "\"'`*<>~\u200b\u200e\u200f\u2060\u2066\u2067\u2068\u2069\ufeff"), " "),
    **dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"), "-"),
}
_STRESS_RE: Final = re.compile(r"(?<![^\W_])_+|_+(?![^\W_])")
_SPELLED_QUARTER_RE: Final = re.compile(r"(?<![^\W_])(first|second|third|fourth|1st|2nd|3rd|4th)[\W_]+quarters?(?![^\W\d_])")


def _plain(text: str) -> str:
    """``text`` in the one form identifiers are read from: NFKC and case folded, no quotes, brackets or stress marks,
    every dash a "-", and every quarter "q1" to "q4". What stands between two things (a comma, a full stop) stays."""
    if not text.isascii():
        text = unicodedata.normalize("NFKC", text)
    text = text.casefold().translate(_PLAIN_CHARS)
    if "_" in text:
        text = _STRESS_RE.sub(" ", text)
    return _SPELLED_QUARTER_RE.sub(lambda m: "q" + _QUARTER_OF[m[1]], text) if "quarter" in text else text


# One period of time in `_plain` text: a year, a quarter, or both in either order ("q3 2024", "2024-q3", "q3 of 2024").
_OF: Final = r"(?:[\s/-]+|\s+of\s+)"
_YEAR: Final = r"(?:19|20)\d\d"


def _period(n: int) -> str:
    return (
        rf"(?:(?<![^\W_])q(?P<q{n}>[1-4])(?:{_OF}(?P<y{n}>{_YEAR}))?(?![^\W_])"
        rf"|(?<!\d)(?P<Y{n}>{_YEAR})(?:{_OF}q(?P<Q{n}>[1-4])(?![^\W_]))?(?!\d))"
    )


_TO: Final = r"\s+(?:to|until|till|through)\s+"
# A range of periods ("2024-2026", "2024-25", "from Q1 2022 to Q3 2024", "Q1 to Q3") holds each one in it. The look at
# one letter first makes the scan of a long request about twice as fast, here and in `_TIME_RE`.
_RANGE_RE: Final = re.compile(
    rf"(?=[qb12])(?:{_period(1)}(?:(?:\s*-\s*|{_TO}){_period(2)}|\s*-\s*(?P<short>\d\d)(?!-?\d))"
    rf"|\bbetween\s+{_period(3)}\s+and\s+{_period(4)})"
)
# A period standing right after a time word, as a word of its own, is a time ("what changed since 2023", "from 2022 to
# 2024"), not part of a document's name, so it is no identifier. Not after "the" ("after the 2023 audit" names one) or
# inside a file name, and "from" only opening a range ("the board pack from Q3 2024" names one). Read in a request
# only: a title's own time words are part of its name ("Changes since 2023"). The list is short and closed: a time
# word it lacks ("in", "during", or one in another language) leaves the year an identifier like any other.
_TIME: Final = rf"(?:q[1-4](?:{_OF}{_YEAR})?|{_YEAR}(?:{_OF}q[1-4]|(?:-\d{{1,4}}){{1,2}})?)(?![\w-]|\.\w)"
# Each time word of `_TIME_RE` holds one of these, so a text with none needs no scan for it.
_TIME_TRIGGERS: Final = ("since", "before", "after", "til", "as", "prior", "from", "between")
_TIME_RE: Final = re.compile(
    rf"(?=[sbautpf])(?<![\w-])(?:{_TIME_WORDS}\s+{_TIME}|from\s+{_TIME}{_TO}{_TIME}|between\s+{_TIME}\s+and\s+{_TIME})"
)


# The words that can be identifiers, as `_word_list` reads them: those with a digit (a dotted number is one). Each is
# found by one scan of the text, so a long request is not read word by word.
_DIGIT_WORD_RE: Final = re.compile(r"(?<![^\W_])(?:\d+(?:\.\d+)+|[^\W_]*\d[^\W_]*)(?![^\W_])")
_MARKED_DIGIT_WORD_RE: Final = regex.compile(
    rf"(?<![{_LETTER}\p{{N}}])(?:\d+(?:\.\d+)+|[{_LETTER}\p{{N}}]*\d[{_LETTER}\p{{N}}]*)(?![{_LETTER}\p{{N}}])"
)
# A word without a digit, as the words beside a dotted number are read.
_LETTER_WORD_RE: Final = regex.compile(rf"(?<![{_LETTER}\p{{N}}])[{_LETTER}]+(?![{_LETTER}\p{{N}}])")


def _is_version(text: str, m: re.Match[str], *, title: bool, beside: Collection[str]) -> bool:
    """Whether the bare dotted number ``m`` is a version: `_VERSION_WORDS` near it or, unless its four parts make it an
    address, in a title at all or in a request next to a word of ``beside``."""
    if title and m.group(0).count(".") < 3:
        return True
    # Scanned in place, by one compiled pattern: a long request can hold a dotted number in every sentence.
    before = _LETTER_WORD_RE.findall(text, max(0, m.start() - 60), m.start())
    after = _LETTER_WORD_RE.findall(text, m.end(), m.end() + 60)
    if any(_word(w) in _VERSION_WORDS for w in before[-2:] + after[:2]):
        return True
    return m.group(0).count(".") < 3 and any(_word(w) in beside for w in before[-1:] + after[:1])


def _within(m: re.Match[str]) -> tuple[Iterable[str], Iterable[str]]:
    """The years and the quarters a range (`_RANGE_RE`) holds: with a year at each end and a quarter at each end, the
    quarters from the one to the other."""
    a, b = (3, 4) if m["q3"] or m["Y3"] else (1, 2)
    year_a, year_b = m[f"y{a}"] or m[f"Y{a}"], m[f"y{b}"] or m[f"Y{b}"]
    quarter_a, quarter_b = int(m[f"q{a}"] or m[f"Q{a}"] or 0), int(m[f"q{b}"] or m[f"Q{b}"] or 0)
    if m["short"]:
        year_b = year_a and year_a[:2] + m["short"]
    first, last = int(year_a or year_b or 0), int(year_b or year_a or 0)
    if not first <= last <= first + 30:
        return (), ()
    years = map(str, range(first, last + 1)) if first < last else ()
    if not (quarter_a and quarter_b):
        return years, ()
    end = quarter_b + 4 * (last - first)
    return years, (f"q{(q - 1) % 4 + 1}" for q in range(quarter_a, min(end, quarter_a + 3) + 1))


def _identifiers(text: str, *, title: bool = False, beside: Collection[str] = ()) -> dict[str, set[str]]:
    """The identifiers ``text`` states, by class. A year or quarter a time word introduces is none in a request, and is
    one in a ``title``; a bare dotted number is one when it is a version (`_is_version`)."""
    found: dict[str, set[str]] = {}
    text = _plain(text)
    if not _DIGIT_RE.search(text):
        return found
    if not title and any(word in text for word in _TIME_TRIGGERS):
        text = _TIME_RE.sub(" ", text)
    if _DOTTED_RE.search(text):
        for m in (_MARKED_DOTTED_CODE_RE if _marked(text) else _DOTTED_CODE_RE).finditer(text):
            found.setdefault("code:" + m.group(1), set()).add(m.group(0))
        text = _without_dotted_codes(text)
    for m in _RANGE_RE.finditer(text):
        for kind, ids in zip(("year", "quarter"), _within(m)):
            if held := set(ids):
                found.setdefault(kind, set()).update(held)
    # Each distinct word is classed once. Only a bare dotted number is judged where it stands, and in a request none is
    # a version without a version word in it or a title that has one.
    versions = title or bool(beside) or any(word in text for word in _VERSION_WORDS)
    digit_word = _MARKED_DIGIT_WORD_RE if _marked(text) else _DIGIT_WORD_RE
    dotted: set[str] = set()
    for word in set(digit_word.findall(text)):
        if not (found_id := _identifier(word)):
            continue
        if found_id[0] != "version":
            found.setdefault(found_id[0], set()).add(found_id[1])
        elif versions:
            dotted.add(word)
    for m in digit_word.finditer(text) if dotted else ():
        if m.group(0) in dotted and _is_version(text, m, title=title, beside=beside):
            found.setdefault("version", set()).add(m.group(0))
            dotted.discard(m.group(0))
    return found


def _holds(held: set[str], asked: set[str]) -> bool:
    """Whether a title's identifiers of a class hold one asked for: the same, or a minor version of an asked major
    ("v2.1" for "v2"). Not the reverse: "API Spec v2" says nothing of v2.1."""
    return bool(held & asked) or any(h.startswith(a + ".") for h in held if "." in h for a in asked)


def _asked_identifiers(request: str, titles: Mapping[str, str]) -> dict[str, set[str]]:
    """The identifiers ``request`` states, a dotted number beside a word of a title that has one included."""
    beside: set[str] = set()
    if _DOTTED_RE.search(request):
        for title in titles.values():
            if _DOTTED_RE.search(title):
                beside |= _visible_words(_plain(title)) - _TITLE_STOP
    return _identifiers(request, beside=beside)


def _contradicted(
    request: str, titles: Mapping[str, str], asked: Mapping[str, set[str]] | None = None,
) -> dict[str, set[str]]:
    """The records whose title holds an identifier of a class the request states (``asked``, when already read), and
    none the request asks for ("Q3-2023-Board-Pack" for "Q3-2024-Board-Pack"), with the classes it contradicts."""
    asked = _asked_identifiers(request, titles) if asked is None else asked
    if not asked:
        return {}
    out: dict[str, set[str]] = {}
    for record, title in titles.items():
        held = _identifiers(title, title=True)
        classes = {kind for kind, ids in asked.items() if held.get(kind) and not _holds(held[kind], ids)}
        if classes:
            out[record] = classes
    return out


def _whole_read_decision(
    request: str, records: list[str], titles: Mapping[str, str] | None = None, mimes: Mapping[str, str] | None = None,
) -> tuple[str | None, str]:
    """`_vetoed_decision`, unless the request gives one record's title exactly (`_exact_names`) and nothing speaks
    against it: then that record (``exact_name``).

    An exact name is the only rule that reads a record the others would not, so it comes last, once every reason to
    read nothing has been tried on the whole request and on what it says besides the name. Where two readings are
    possible, the one that reads nothing wins: the model keeps the fetch tool, and a wrong document read whole answers
    for the right one."""
    titles = dict(titles or {})
    names = _exact_names(request, titles, mimes or {}) if records else _ExactNames(frozenset(), frozenset(), request, request)
    asked = _asked_identifiers(names.stated, titles)
    contradicted = _contradicted(request, titles, asked)
    # A quoted title is a name through and through, its time words too ("\"Changes since 2023\""), so the request
    # states its identifiers. A typed one is not: "after 2023 Summary.pdf was published" is a time.
    dropped = {r: kinds for r, kinds in contradicted.items() if r not in names.quoted}
    target, reason = _vetoed_decision(request, records, titles, asked, dropped)
    given = names.quoted | names.typed
    if not given:
        return target, reason
    nothing = (None, reason if target is None else "named_joined")
    if len(given) > 1:
        # Two titles given exactly are two documents; alike ones are judged as such by the rules above.
        return nothing if len({frozenset(_visible_words(titles[r])) for r in given}) > 1 else (target, reason)
    record = next(iter(given))
    if record in dropped:
        return target, reason
    if reason == "named_absent" and record not in contradicted:
        return target, reason
    besides = _asked_identifiers(names.rest, titles) if asked else {}
    if besides and _asked_for_is_absent(names.rest, records, titles, besides, _contradicted(names.rest, titles, besides)):
        return None, "named_absent"  # "\"Board Pack 2023\" and the Board Pack 2024"
    if _MULTI_TARGET_RE.search(names.rest):
        return None, "compares"
    other = _other_document(names.rest, record, titles)
    if other == "joined":
        return nothing
    # An unquoted name ends where its file-shaped word does, so a title equal to that prefix ("Q3-2024") never
    # replaces a record the request names more fully ("the Q3-2024 board pack"), however the ranking judged it.
    if other or (names.typed and (
        set(_name_matches(request, {r: t for r, t in titles.items() if r not in dropped})) - given
        or (target != record and reason in {"named", "named_off_ranking"})
    )):
        return target, reason
    return record, "exact_name"


def _other_document(rest: str, record: str, titles: Mapping[str, str]) -> str | None:
    """How ``rest``, what the request says besides ``record``'s exact name (`_ExactNames`), names another title:
    ``joined`` to that name as a second document ("\"Board Pack\" and the 2023 board pack"), ``named`` when it is not
    ("the \"Leave\" section of the HR Policy"), or not at all. A title is named by all of its words, by a word no
    other title has when it does not hold the exact one, and joined also by any word the exact one lacks."""
    pieces = _request_pieces(rest)
    words = _quarters([p if _JOINER_MARK_RE.fullmatch(p) or p in _JOINERS else _word(p) for p in pieces])
    said, exact = set(words), _visible_words(titles[record])
    marks = [i for i, word in enumerate(words) if word == _NAME_MARK]
    joiners = [i for i, word in enumerate(words) if word in _JOINERS or _JOINER_MARK_RE.fullmatch(word)]
    before, after = [i for i in joiners if i < marks[-1]], [i for i in joiners if i > marks[0]]
    beside = set(words[:before[-1]] if before else ()) | set(words[after[0]:] if after else ())
    # A word of its own is one no other retrieved title has, as in `_name_matches`.
    owners = Counter(word for title in titles.values() for word in _title_tokens(title))
    named = False
    for other, title in titles.items():
        whole = _visible_words(title) - _TITLE_STOP
        if other == record or not whole:
            continue
        if (whole if whole <= said else whole - exact) & beside:
            return "joined"
        named |= whole <= said or (
            not exact <= whole and any(owners[word] == 1 for word in _title_tokens(title) & said)
        )
    return "named" if named else None


def _joined_to_another(request: str, record: str, titles: Mapping[str, str]) -> bool:
    """Whether the request joins ``record``'s title to another title it names, judged on the words, whichever rule
    the ranking reached first ("\"HR Policy\" and the travel policy", "the 2024 board pack and HR policy"). A title
    whose words all sit in this one is never named, so its join is judged by `_contained_title_joined` ("\"Board Pack
    Notes\" and the board pack")."""
    words = _visible_words(titles[record])
    if any(_joined(request, words, other) for r, other in _name_matches(request, titles).items() if r != record):
        return True
    return any(
        _contained_title_joined(request, words, contained)
        for r, title in titles.items() if r != record and (contained := _visible_words(title)) <= words
    )


def _asked_for_is_absent(
    request: str, records: list[str], titles: Mapping[str, str], asked: Mapping[str, set[str]],
    dropped: Mapping[str, set[str]],
) -> bool:
    """Whether the titles that contradict the request (``dropped``) show that the document it asks for was not
    retrieved: it also names some of them by other words, and no one record left holds each identifier they
    contradicted and all of those words."""
    if not dropped:
        return False
    # The request's words as written: a title word (plural "s" dropped, `_word`) is in it as itself or with the "s".
    words = set(_TITLE_TOKEN_RE.findall(_without_dotted_codes(request.casefold())))

    def naming(record: str) -> set[str]:
        # The request's words that name the title and are not identifiers ("board pack" in "Q3-2023-Board-Pack").
        return {
            w for w in _visible_words(_without_dotted_codes(titles[record]))
            if (w in words or w + "s" in words) and _identifier(w) is None
        }

    # A dropped title the request names by other words is a sibling of the document asked for ("Invoice 2023-114"
    # is not), and a record left is that document only if it holds the identifiers and the words naming every sibling
    # ("Q3-2024-Board-Minutes" holds 2024 but not the pack; "Annual Report 2024" holds "annual", one of the words of
    # "the 2024 annual board pack", but not those that name "Board Pack 2023").
    left = [r for r in set(records) - set(dropped) if r in titles]
    # With no titled record left to be the one asked for, one sibling is enough to say it is absent.
    siblings = {r: n for r in dropped if (n := naming(r))} if left else next(
        ({r: n} for r in dropped if (n := naming(r))), {},
    )
    if siblings:
        kinds, needs = set().union(*(dropped[r] for r in siblings)), set().union(*siblings.values())
        if not any(
            needs <= _visible_words(_without_dotted_codes(titles[r]))
            and all(_holds(held.get(kind, set()), asked[kind]) for kind in kinds)
            for r in left if (held := _identifiers(titles[r], title=True))
        ):
            return True
    return False


def _vetoed_decision(
    request: str, records: list[str], titles: dict[str, str], asked: Mapping[str, set[str]],
    dropped: Mapping[str, set[str]],
) -> tuple[str | None, str]:
    """`_ranked_decision` with the titles that contradict an identifier the request states (``dropped``, of
    `_contradicted`) out of the naming: a title of another year, quarter, version or code is not the document asked
    for, and per-word naming cannot see that ("Q3-2024-Board-Pack" shares each of its words with a Q3-2023 or a
    Q4-2024 sibling). None (``named_absent``) when some the request also names by other words were dropped and no one
    record left holds each identifier they contradicted and all of those words: the document asked for was not
    retrieved."""
    if not records:
        return None, "no_passages"
    whole = _ranked_decision(request, records, titles)
    # A request for two documents reads none whichever title the veto drops, and a dropped one can be the second.
    if not dropped or whole[1] in _TWO_DOCUMENTS:
        return whole
    if _asked_for_is_absent(request, records, titles, asked, dropped):
        return None, "named_absent"
    # The passages stay as retrieved: a dropped record still leads the ranking and counts in the share, so the veto
    # never makes a weakly named or minor record the clear target; it is only never read itself.
    kept = {r: t for r, t in titles.items() if r not in dropped}
    # With every title dropped this is what `_ranked_decision` gives with none, without reading the request again.
    target, reason = _ranked_decision(request, records, kept) if kept else (
        (None, "compares") if _MULTI_TARGET_RE.search(request) else _share_target(records)
    )
    if target in dropped or (reason == "unnamed_share" and target != whole[0]):
        # A dropped record is never read, and with its name gone the share rule must not read one it did not.
        return None, "unnamed_split"
    # The dropped title can be the second document the request joins to this one.
    return (None, "named_joined") if target and _joined_to_another(request, target, titles) else (target, reason)


def _ranked_decision(
    request: str, records: list[str], titles: Mapping[str, str] | None = None,
) -> tuple[str | None, str]:
    """The record read whole, and why (one of `WHOLE_READ_REASONS`). The one record a whole-document request is about, judged on the passages the retrieval returned
    (``records``: their record ids, most relevant first), before the evidence budget or the read cut them, when the
    request compares nothing.

    Named (by title words no other retrieved title has, ``titles``): the record named most strongly
    (`_naming_strength`), however the retrieval split the passages; a record the first passage is not from must lead
    the first passage's record by two words, or lead it by a quarter, and records named equally are told apart only by
    the first passage's being one of them. Two records joined as two ("the plan and the
    report", "Harbourline, then Tidewatch") get no read, whatever each matched; "the leave section of the employee
    handbook" beside a "Leave Policy" is one document. A named record the read goes ahead beside keeps its best
    passage (`_read_turn_order`).

    Unnamed: the first passage's record, when it holds at least 60 % of the passages and no other record more than
    half as many. None: no single clear target, and the model keeps the fetch tool."""
    if not records:
        return None, "no_passages"
    titles = dict(titles or {})
    group = _alike_groups(titles)
    if not group:
        return _decide(request, records, titles)
    # Titles alike word for word ("Third Quarter Results" and "Q3 Results" once a quarter is one word) are one
    # candidate to the rules below: no title word of their own tells them apart. Asked for on both sides of a joiner,
    # they are two documents; chosen, the one the ranking leads with is read, and neither when it leads with another.
    by_words: dict[frozenset[str], list[str]] = {}
    for record in group:
        by_words.setdefault(frozenset(_visible_words(titles[record])), []).append(record)
    if any(_split_across_joiner(request, words, [titles[r] for r in members]) for words, members in by_words.items()):
        return None, "named_joined"
    target, reason = _decide(
        request, [group.get(r, r) for r in records], {r: t for r, t in titles.items() if group.get(r, r) == r},
    )
    if reason == "unnamed_share":
        # Alike titles are one candidate to naming only: their passages are still two documents' to the share rule.
        return _share_target(records)
    if target is None or target not in group.values():
        return target, reason
    asked = set(_quarters([_word(p) for p in _request_pieces(request)]))
    pair = _visible_words(titles[target])
    others = set().union(*(_visible_words(t) for r, t in titles.items() if group.get(r) != target)) - pair
    if group.get(records[0]) == target and not asked & others:
        return records[0], reason
    # The ranking leads with another record, or the request also uses words of other titles that name none of them
    # ("the Q3 board pack" beside two board packs): the pair is not clearly the one asked for.
    return None, "named_tie_off_ranking"


def _decide(request: str, records: list[str], titles: Mapping[str, str]) -> tuple[str | None, str]:
    """`_whole_read_decision` once titles alike word for word are one candidate."""
    if _MULTI_TARGET_RE.search(request):
        return None, "compares"
    top = records[0]
    named = _name_matches(request, titles or {})
    if named:
        strongest = max(_naming_strength(words) for words in named.values())
        leaders = [record for record, words in named.items() if _naming_strength(words) == strongest]
        if len(leaders) > 1 and top not in leaders:
            return None, "named_tie_off_ranking"  # named equally, and the ranking does not lead with either
        target = top if top in leaders else leaders[0]
        lead = strongest - _naming_strength(named.get(top, set()))
        quarter = any(_QUARTER_WORD_RE.fullmatch(word) for word in named[target])
        if target != top and lead < 4 and not quarter:
            # Off the record the ranking leads with only by two words or a quarter: one word ("report"), or one more
            # than the first record's, is not enough ("the travel policy (यात्रा नीति)" names an English and a Hindi
            # title, "the Q3 earnings call transcript" a transcript and a quarter's press release).
            return None, "named_lead_too_small"
        # A title whose words all sit in the target's is never named, so a join to it is judged on how the request
        # splits their words around a joiner (`_contained_title_joined`).
        visible = {record: _visible_words(title) for record, title in (titles or {}).items()}
        if any(
            _contained_title_joined(request, visible[target], words)
            for other, words in visible.items() if other != target and words <= visible[target]
        ):
            return None, "contained_title_joined"
        if any(_joined(request, named[target], words) for other, words in named.items() if other != target):
            # Two documents named as two ("the policy and the handbook"), however many title words each matched.
            return None, "named_joined"
        return target, "named" if target == top else "named_off_ranking"
    return _share_target(records)


def _share_target(records: list[str]) -> tuple[str | None, str]:
    """The share rule: the first passage's record, when it holds at least `_TARGET_SHARE` of the passages and no other
    record more than half as many."""
    top = records[0]
    counts = sorted((records.count(r) for r in set(records) if r != top), reverse=True)
    held = records.count(top)
    if held < _TARGET_SHARE * len(records) or (counts and 2 * counts[0] > held):
        return None, "unnamed_split"
    return top, "unnamed_share"


def _unit_mimes(units: list[dict[str, Any]], records: Mapping[str, Any]) -> dict[str, str]:
    """Each retrieved record's mime type, by record id: an upload's name is stored without its extension."""
    mimes: dict[str, str] = {}
    for unit in units:
        record_id = (unit.get("metadata") or {}).get("recordId")
        mime = (records.get(unit.get("virtual_record_id") or "") or {}).get("mime_type")
        if record_id and mime:
            mimes.setdefault(str(record_id), str(mime))
    return mimes


def _unit_records(units: list[dict[str, Any]]) -> list[str]:
    """The record id of each passage the retrieval returned, most relevant first, one per block link (as the evidence
    counts them): the whole set, before the evidence budget or the read cut it."""
    seen: set[str] = set()
    records: list[str] = []
    for unit in units:
        url = unit.get("block_web_url")
        record_id = (unit.get("metadata") or {}).get("recordId")
        if url and record_id and url not in seen:
            seen.add(url)
            records.append(str(record_id))
    return records


def _unit_titles(units: list[dict[str, Any]], records: Mapping[str, Any]) -> dict[str, str]:
    """Each retrieved record's title, by record id."""
    titles: dict[str, str] = {}
    for unit in units:
        record_id = (unit.get("metadata") or {}).get("recordId")
        record = records.get(unit.get("virtual_record_id") or "") or {}
        title = record.get("record_name") or (unit.get("metadata") or {}).get("recordName")
        if record_id and title:
            titles.setdefault(str(record_id), str(title))
    return titles


def _read_turn_order(
    units: list[dict[str, Any]], target: str, top_n: int, named: set[str] = frozenset(),  # type: ignore[assignment]
) -> tuple[list[dict[str, Any]], int]:
    """The units of a server-read turn in the order its evidence takes them: the target's best passage, then the
    best passage of every other record in the first ``top_n`` passages (what an ordinary turn would show), of every
    record holding at least 20 % of the retrieval and of every record the request names, most relevant first; then
    the rest. The count is how many lead, which the evidence always shows: the read never hides a record an
    ordinary turn would have shown, whatever its title says."""
    records = _unit_records(units)
    total = len(records) or 1
    kept = {target} | set(records[:top_n]) | named
    kept |= {r for r in set(records) if records.count(r) >= _KEEP_SHARE * total}
    lead: list[dict[str, Any]] = []
    for unit in units:
        record_id = str((unit.get("metadata") or {}).get("recordId") or "")
        if record_id in kept and unit.get("block_web_url"):
            kept.discard(record_id)
            lead.append(unit)
    rest = [u for u in units if all(u is not k for k in lead)]
    return [*lead, *rest], len(lead)


EXTENT_PENDING_STATE_KEY: Final = "private_extent_pending"


@dataclass(frozen=True)
class ExtentDecision:
    """The whole-read decision a Private turn's own rules make, before any evidence is placed: ``decided`` when the
    request needs whole documents, ``candidate`` when it does not and yet the read would happen if it did, otherwise
    ``none``; with the record its rule chose and why."""

    kind: str
    target: str | None = None
    reason: str | None = None


async def apply_and_read_prefetch(
    context: AgentContext,
    goal: Goal,
    prefetch_result: PrefetchResult | None,
    *,
    registry: Any,  # noqa: ANN401 - the run's ToolRegistry
    log: logging.Logger,
    agent: Any = None,  # noqa: ANN401
) -> None:
    """A chat turn's prefetch, folded in (`apply_prefetch`) and its whole target read (`read_whole_target`). With
    extent judges on, a Private turn only decides here (`_decide_extent`); the seam at the start of
    `read_whole_target` runs the judges, then places the evidence once, for the decision they leave."""
    from app.agents.chat_modes import extent

    if turn_profile(context).private and extent.enabled(context):
        context.tool_state[EXTENT_PENDING_STATE_KEY] = (_decide_extent(context, goal, prefetch_result), prefetch_result)
    else:
        apply_prefetch(context, goal, prefetch_result, registry=registry, log=log)
    await read_whole_target(context, goal, log=log, agent=agent)


def _decide_extent(context: AgentContext, goal: Goal, prefetch_result: PrefetchResult | None) -> ExtentDecision:
    """The decision `_apply_private_prefetch` would make, measured without writing anything: no record is noted as
    shown, no id is minted on the turn's mapper, and the goal, the context and the tool state are left as they are.
    What a whole-read turn would show in part is judged on a local copy of the shown passages (main's rule: a read
    happens when any record is shown in part)."""
    from app.agents.agent_loop.private_turn import (
        evidence_share,
        fixed_tool_turn,
        measuring_only,
    )

    if not fixed_tool_turn(context):
        return ExtentDecision("none")
    if prefetch_result is None or prefetch_result.is_empty:
        return ExtentDecision("decided" if context.needs_whole_document else "none")
    state = context.tool_state
    with measuring_only():
        plan = _plan_private_evidence(context, goal, prefetch_result, _prefetch_notes(prefetch_result), whole=True)
        if context.needs_whole_document:
            return ExtentDecision("decided", plan.decided, plan.reason)
        if not plan.target:
            return ExtentDecision("none", None, plan.reason)
        mapper = plan.mapper.copy()
        passages = passages_from_units(
            plan.ordered, plan.records, mapper, max_tokens=evidence_share(context, goal.request_text(), whole_read=True),
            first_max_tokens=plan.ordinary, keep=plan.lead, trim_first=True,
        )
    shown_refs = {passage.ref for passage in passages}
    shown_urls = {url for unit in plan.units if (url := unit.get("block_web_url")) and mapper.peek_ref(url) in shown_refs}
    shown_vrids = {unit.get("virtual_record_id") for unit in plan.units if unit.get("block_web_url") in shown_urls}
    units = [
        *(state.get("final_results") or ()),
        *(result for result in prefetch_result.final_results if result.get("block_web_url") in shown_urls),
    ]
    records = {
        **(state.get("virtual_record_id_to_result") or {}),
        **{vrid: r for vrid, r in prefetch_result.virtual_record_id_to_result.items() if vrid in shown_vrids},
    }
    in_part = passages and _shown_in_part(context, passages, mapper, units=units, records=records)
    return ExtentDecision("candidate" if in_part else "none", plan.target, plan.reason)


async def _settle_extent(
    context: AgentContext, goal: Goal, decision: ExtentDecision, prefetch_result: PrefetchResult | None,
    *, log: logging.Logger,
) -> None:
    """The extent seam: the judges run, then the evidence is placed once, for the final decision. A promoted turn is
    placed as a lexically whole one; a veto in part as an ordinary one; a veto for several documents keeps the
    whole-document hint and reads nothing. Every abstention, and a kept decision, places today's turn."""
    from app.agents.agent_loop.private_turn import WHOLE_READ_TARGET_STATE_KEY
    from app.agents.chat_modes import extent

    request = extent.ExtentRequest(context, goal, decision.kind, decision.target, decision.reason)  # type: ignore[arg-type]
    settled = await extent.settle(request, context)
    verdict = settled.chosen[1] if settled.chosen else None
    if verdict is not None and verdict.kind in ("read", "no_read") and verdict.detail != "several":
        context.needs_whole_document = verdict.kind == "read"
        context.tool_state["needs_whole_document"] = context.needs_whole_document
    _apply_private_prefetch(
        context, goal, prefetch_result, log=log, suppress_target=verdict == extent.NO_READ_SEVERAL,
    )
    extent.log_turn(context, request, settled, read=bool(context.tool_state.get(WHOLE_READ_TARGET_STATE_KEY)))


async def read_whole_target(context: AgentContext, goal: Goal, *, log: logging.Logger, agent: Any = None) -> None:  # noqa: ANN401
    """Reads the record `_apply_private_prefetch` chose for a whole-document request into the person's message, so
    the first model call has it and no tool round-trip is needed: the same read as the model's ``mode="full"``
    fetch (the asker's access checked again, in order or ranked, within the turn's room, the "record continues"
    line when cut). A read that returns nothing, or fails, leaves the model the fetch tool, with the hint: the turn
    answers from its evidence as it would without the read."""
    from app.agents.actions.knowledge_graph.ops.fetch import (
        NO_ROOM_NOTE,
        execute_fetch_record,
        is_unread_answer,
    )
    from app.agents.agent_loop.private_turn import (
        PARTIAL_EVIDENCE_STATE_KEY,
        WHOLE_READ_FALLBACK_STATE_KEY,
        WHOLE_READ_HISTORY_STATE_KEY,
        WHOLE_READ_TARGET_STATE_KEY,
        restore_history,
        shrink_history_for_read,
    )

    state = context.tool_state
    pending = state.pop(EXTENT_PENDING_STATE_KEY, None)
    if pending is not None:
        await _settle_extent(context, goal, *pending, log=log)
    record_id = state.pop(WHOLE_READ_TARGET_STATE_KEY, None)
    if not record_id:
        state.pop(WHOLE_READ_HISTORY_STATE_KEY, None)
        return
    shrunk = await shrink_history_for_read(agent, context)
    read = None
    try:
        output, mapper = await execute_fetch_record(
            context=context, virtual_records=state.setdefault("virtual_record_id_to_result", {}),
            citation_ref_mapper=state.get("citation_ref_mapper"), record_ids=[record_id],
            reason="Reading the document the request is about", whole_record=True,
        )
        if mapper is not None:
            state["citation_ref_mapper"] = mapper
        data, images = _read_parts(output.data) if output.success else (None, [])
        # A typed answer that read nothing (outside the filters, not ready yet) is no document text.
        if data and data != NO_ROOM_NOTE and not is_unread_answer(data):
            read = data
            if images:
                # A multimodal read's images go in the first call beside its text: the fetch already counted the
                # record as read, so a later fetch of it would be refused.
                context.attachment_image_blocks = [*context.attachment_image_blocks, *images]
                goal.constraints.append(RETRIEVED_IMAGES_NOTE)
    except Exception as exc:  # the read is an addition to the turn: whatever fails in it must not fail the turn
        log_failure(log, "prefetch.private_whole_read_failed", exc, include_error_text=False)
    fallback = state.pop(WHOLE_READ_FALLBACK_STATE_KEY, None)
    if read:
        part = f"{WHOLE_READ_NOTE}\n{read.strip()}"
        # The answer is about the record read: the others' best passages beside it are context, so only the read decides
        # the partial note (a read that stopped short still sets it, `PARTIAL_READ_STATE_KEY`).
        state[PARTIAL_EVIDENCE_STATE_KEY] = {record_id} & set(state.get(PARTIAL_EVIDENCE_STATE_KEY) or ())
    else:
        part = WHOLE_DOCUMENT_HINT
        if fallback is not None:
            # No read: the evidence is what an ordinary turn shows, not the share it gave up for the read.
            _restore_ordinary_evidence(context, goal, fallback)
        if shrunk:
            await restore_history(agent, context)
    goal.attachment_text = f"{goal.attachment_text}\n\n{part}" if goal.attachment_text else part
    if not read and fallback is not None:
        from app.agents.agent_loop.private_turn import PLACED_TOKENS_STATE_KEY
        from app.ai_mode.tokens import estimate_tokens

        # The hint is in the message too: what a later fetch's room is measured against.
        state[PLACED_TOKENS_STATE_KEY] = estimate_tokens(goal.request_text())
    log.debug("prefetch.private whole_read=%s", bool(read))


def _read_parts(data: object) -> tuple[str | None, list[dict[str, Any]]]:
    """A fetch result's text and images: a string, or the text and image parts a multimodal fetch returns."""
    if isinstance(data, str):
        return data, []
    if not isinstance(data, list):
        return None, []
    from app.agent_loop_lib.core.messages import ImagePart, TextPart, image_data_url

    text = "\n".join(part.text for part in data if isinstance(part, TextPart))
    images = [{"image_url": {"url": image_data_url(part.source)}} for part in data if isinstance(part, ImagePart)]
    return text or None, images


def _record_shown(
    context: AgentContext, prefetch_result: Any, units: list[dict[str, Any]],  # noqa: ANN401
    passages: list[ShownPassage], mapper: CitationRefMapper,
) -> None:
    """Records as read the prefetched units ``passages`` show. Only what the model was shown counts as read: the
    answer's readers are judged on these records, so a passage the evidence share left out must not hide the answer
    from someone who cannot open it."""
    from app.modules.agents.qna.chat_state import remember_shown_results

    shown_refs = {passage.ref for passage in passages}
    shown_urls = {
        url for unit in units
        if (url := unit.get("block_web_url")) and mapper.peek_ref(url) in shown_refs
    }
    shown_units = [unit for unit in units if unit.get("block_web_url") in shown_urls]
    shown_vrids = {unit.get("virtual_record_id") for unit in shown_units}
    records = {
        vrid: record for vrid, record in prefetch_result.virtual_record_id_to_result.items() if vrid in shown_vrids
    }
    state = context.tool_state
    state["final_results"] = [
        *state.get("final_results", []),
        *(result for result in prefetch_result.final_results if result.get("block_web_url") in shown_urls),
    ]
    state["virtual_record_id_to_result"] = {**state.get("virtual_record_id_to_result", {}), **records}
    state["tool_records"] = [
        *state.get("tool_records", []),
        *(record for record in prefetch_result.tool_records if record.get("virtual_record_id") in shown_vrids),
    ]
    remember_shown_results(state, shown_units, records)


def _restore_ordinary_evidence(context: AgentContext, goal: Goal, fallback: dict[str, Any]) -> None:
    """Replaces the evidence a server-read turn shrank with the ordinary turn's, keeping every passage already shown
    (their ids are minted, so they stay in the message)."""
    from app.agents.agent_loop.private_turn import (
        PARTIAL_EVIDENCE_STATE_KEY,
        PLACED_TOKENS_STATE_KEY,
        SHOWN_STATE_KEY,
    )
    from app.ai_mode.tokens import estimate_tokens

    state = context.tool_state
    before: list[ShownPassage] = state.get(SHOWN_STATE_KEY) or []
    mapper = state.get("citation_ref_mapper") or fallback["mapper"]
    # Planned on a copy: an id is minted only for a passage the restore keeps, so the answer cannot cite one it
    # never shows.
    plan = mapper.copy()
    ordinary = passages_from_units(
        fallback["units"], fallback["records"], plan, max_tokens=fallback["share"],
        first_max_tokens=fallback["share"], trim_first=True,
    )
    shown_before = {p.ref for p in before}
    # The passages already shown stay (their ids are in the message) and are charged first, each once; new ones
    # fill only what is left of the ordinary share, so the restored evidence never grows past it.
    room = fallback["share"] - sum(p.tokens for p in before) if fallback["share"] is not None else None
    admitted: list[ShownPassage] = []
    for passage in ordinary:
        if passage.ref in shown_before:
            admitted.append(passage)
            continue
        if room is not None:
            if passage.tokens > room:
                continue
            room -= passage.tokens
        admitted.append(dataclasses.replace(passage, ref=mapper.get_or_create_ref(plan.ref_to_url[passage.ref])))
    ordinary = admitted
    kept_before = [p for p in before if p.ref not in {o.ref for o in ordinary}]
    passages = [*ordinary, *kept_before]
    newly_shown = [p for p in ordinary if p.ref not in shown_before]
    _record_shown(context, fallback["prefetch"], fallback["units"], newly_shown, mapper)
    # What is shown in part after the restore, and the counts of a record still partial.
    state[PARTIAL_EVIDENCE_STATE_KEY] = _shown_in_part(context, passages, mapper)
    _note_lead_coverage(context, passages, mapper)
    shown = _evidence_message(fallback["notes"], passages, "")
    if fallback["shown"] and fallback["shown"] in (goal.attachment_text or ""):
        goal.attachment_text = goal.attachment_text.replace(fallback["shown"], shown, 1)
    state[SHOWN_STATE_KEY] = passages
    # Measured once, on the message as it now stands (the restored evidence is already in it).
    state[PLACED_TOKENS_STATE_KEY] = estimate_tokens(goal.request_text())


def _evidence_message(notes: list[str], passages: list[ShownPassage], hint: str) -> str:
    return "\n\n".join(part for part in ("\n".join(n.strip() for n in notes), evidence_text(passages), hint) if part)


def _read_fits(
    context: AgentContext, goal: Goal, notes: list[str], ordered: list[dict[str, Any]], lead: int,
    records: Mapping[str, Any], mapper: CitationRefMapper, ordinary: int | None,
) -> tuple[int, int] | None | bool:
    """Whether a server read is worth its place: the passages that must stay beside it fit an ordinary turn's
    evidence, and the room left for the read, once the history keeps only what it must (`history_for_read`), is at
    least an ordinary fetch. Returns the history plan for `shrink_history_for_read` (tokens, turns kept), True when
    the history need not give way, or False. Measured on a copy of the mapper, so no id is minted for a turn that
    will not read."""
    from app.agents.agent_loop.private_turn import (
        evidence_share,
        history_for_read,
        whole_read_room,
    )
    from app.ai_mode.tokens import estimate_tokens

    must = passages_from_units(ordered[:lead], records, mapper.copy(), max_tokens=None)
    if len(must) < lead or sum(p.tokens for p in must) > (ordinary or 0):
        return False
    share = evidence_share(context, goal.request_text(), whole_read=True)
    shown = passages_from_units(
        ordered, records, mapper.copy(), max_tokens=share, first_max_tokens=ordinary, keep=lead, trim_first=True,
    )
    placed = estimate_tokens(goal.request_text()) + estimate_tokens(_evidence_message(notes, shown, ""))
    seeded = int(context.tool_state.get(HISTORY_TOKENS_STATE_KEY) or 0)
    plan = history_for_read(context, goal.request_text(), placed)
    history = min(seeded, plan[0]) if plan else seeded
    room = whole_read_room(context, placed, history)
    if room is not None and room < (turn_profile(context).budget.fetch_tokens or 0):
        return False
    return (plan[0], plan[1]) if plan and plan[0] < seeded else True


def _shown_coverage(
    context: AgentContext, passages: list[ShownPassage], mapper: CitationRefMapper,
    *, units: list[dict[str, Any]] | None = None, records: dict[str, Any] | None = None,
) -> dict[str, tuple[int, int]]:
    """For each record the passages come from, how many of its blocks they show and how many it has
    (`analyze_coverage`); a record whose blocks are not known is left out, so no note is added on a guess. Read from
    the turn's shown results, or from ``units`` and ``records`` when given."""
    from app.modules.agents.record_escalation import analyze_coverage

    units = context.tool_state.get("final_results") or () if units is None else units
    records = context.tool_state.get("virtual_record_id_to_result") or {} if records is None else records
    whole = {mapper.ref_to_url.get(p.ref) for p in passages if not p.trimmed}
    cut = {mapper.ref_to_url.get(p.ref) for p in passages if p.trimmed}
    coverage = analyze_coverage([u for u in units if u.get("block_web_url") in whole], records)
    # A passage cut to fit showed only the start of its blocks: they do not count as held, and its record is partial.
    for record_id, (_, total) in analyze_coverage([u for u in units if u.get("block_web_url") in cut], records).items():
        held = coverage.get(record_id, (0, total))[0]
        coverage[record_id] = (min(held, max(total - 1, 0)), total)
    return coverage


def _note_lead_coverage(context: AgentContext, passages: list[ShownPassage], mapper: CitationRefMapper) -> None:
    """Records, for the partial-answer note, how much of the record the evidence leads with the passages show."""
    from app.agents.agent_loop.private_turn import note_partial_coverage

    if not passages:
        return
    coverage = _shown_coverage(context, passages, mapper)
    units = context.tool_state.get("final_results") or ()
    titles = _unit_titles(list(units), context.tool_state.get("virtual_record_id_to_result") or {})
    # The first passage whose record is still shown only in part: a record shown whole needs no note.
    for passage in passages:
        record = _unit_records([u for u in units if u.get("block_web_url") == mapper.ref_to_url.get(passage.ref)])
        if record and record[0] in coverage and coverage[record[0]][0] < coverage[record[0]][1]:
            note_partial_coverage(context, *coverage[record[0]], titles.get(record[0]), record[0])
            return


def _shown_in_part(
    context: AgentContext, passages: list[ShownPassage], mapper: CitationRefMapper,
    *, units: list[dict[str, Any]] | None = None, records: dict[str, Any] | None = None,
) -> set[str]:
    """The records whose blocks the passages shown leave some out of (`_shown_coverage`)."""
    coverage = _shown_coverage(context, passages, mapper, units=units, records=records)
    return {record_id for record_id, (held, total) in coverage.items() if held < total}


def _person_words(goal: Goal) -> str:
    """What the person typed, without what they attached (`Goal.request_text` adds it, and so does the factory to the
    description): the names and years inside an attachment ask for no document."""
    words = goal.user_message if goal.user_message is not None else goal.description
    return words.removesuffix(f"\n\n{goal.attachment_text}") if goal.attachment_text else words


def _prefetch_notes(prefetch_result: PrefetchResult | None) -> list[str]:
    """What a search that was filtered, failed or was cut says beside its passages, and one whose hits were chosen."""
    notes: list[str] = []
    if prefetch_result is not None and prefetch_result.filter_notice:
        notes.append(filter_notice_constraint(prefetch_result.filter_notice))
    elif prefetch_result is not None and prefetch_result.failure_notice:
        notes.append(search_failure_constraint(prefetch_result.failure_notice, can_search=True))
    elif prefetch_result is not None and prefetch_result.incomplete_notice:
        notes.append(search_incomplete_constraint(prefetch_result.incomplete_notice, can_search=True))
    if prefetch_result is not None and prefetch_result.chosen_note:
        notes.append(prefetch_result.chosen_note.strip())
    return notes


@dataclass
class _EvidencePlan:
    mapper: CitationRefMapper
    units: list[dict[str, Any]]
    records: dict[str, Any]
    ordinary: int | None
    titles: dict[str, str]
    words: str = ""
    unit_records: list[str] = dataclasses.field(default_factory=list)
    target: str | None = None
    reason: str | None = None
    decided: str | None = None
    ordered: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    lead: int = 1
    history_plan: tuple[int, int] | None = None


def _plan_private_evidence(
    context: AgentContext, goal: Goal, prefetch_result: PrefetchResult, notes: list[str], *, whole: bool,
    suppress_target: bool = False,
) -> _EvidencePlan:
    """How a non-empty prefetch would be laid out, before anything is placed: the whole-read decision (``whole``: a
    fixed-tool turn that needs whole documents), whether the record chosen fits, and the order the units take."""
    from app.agents.agent_loop.private_turn import evidence_share

    units = prefetch_result.ranked_results or prefetch_result.final_results
    records = prefetch_result.virtual_record_id_to_result
    plan = _EvidencePlan(
        mapper=context.tool_state.get("citation_ref_mapper") or prefetch_result.citation_ref_mapper, units=units,
        records=records, ordinary=evidence_share(context, goal.request_text()), titles=_unit_titles(units, records),
    )
    plan.ordered = units
    if whole:
        # Judged on the whole retrieval, before the evidence gives way to the read.
        plan.unit_records, plan.words = _unit_records(units), _person_words(goal)
        plan.target, plan.reason = _whole_read_decision(
            plan.words, plan.unit_records, plan.titles, _unit_mimes(units, records),
        )
        plan.decided = plan.target
        if suppress_target:
            plan.target = None
    if plan.target:
        ordinary_count = len(passages_from_units(
            units, records, plan.mapper.copy(), max_tokens=plan.ordinary, first_max_tokens=plan.ordinary,
            trim_first=True,
        ))
        named = _named_records(plan.words, plan.titles)
        plan.ordered, plan.lead = _read_turn_order(units, plan.target, ordinary_count, named)
        fits = _read_fits(context, goal, notes, plan.ordered, plan.lead, records, plan.mapper, plan.ordinary)
        if not fits:
            plan.target, plan.ordered, plan.lead = None, units, 1
        elif isinstance(fits, tuple):
            plan.history_plan = fits
    return plan


def _apply_private_prefetch(
    context: AgentContext, goal: Goal, prefetch_result: PrefetchResult | None, *, log: logging.Logger,
    suppress_target: bool = False,
) -> None:
    """A Private-mode prefetch: the passages go into the person's message, within the evidence budget, each under
    its citation id (`evidence.passages_from_units`), so the system prompt stays the same bytes every turn. Their
    ids are the only ones the answer may cite. A search that failed or was cut says so in the same message. With
    ``suppress_target`` (an extent judge found several documents asked for), nothing is read and the hint stays."""
    from app.agents.agent_loop.private_turn import (
        PARTIAL_EVIDENCE_STATE_KEY,
        PLACED_TOKENS_STATE_KEY,
        SHOWN_STATE_KEY,
        WHOLE_READ_FALLBACK_STATE_KEY,
        WHOLE_READ_HISTORY_STATE_KEY,
        WHOLE_READ_TARGET_STATE_KEY,
        evidence_share,
        fixed_tool_turn,
    )
    from app.ai_mode.tokens import estimate_tokens

    _report_chosen_note(context, prefetch_result)
    notes = _prefetch_notes(prefetch_result)
    passages: list[ShownPassage] = []
    mapper = CitationRefMapper()
    fixed_tools = fixed_tool_turn(context)
    target = None
    history_plan: tuple[int, int] | None = None
    fallback: dict[str, Any] | None = None
    if prefetch_result is not None and not prefetch_result.is_empty:
        whole = fixed_tools and context.needs_whole_document
        plan = _plan_private_evidence(
            context, goal, prefetch_result, notes, whole=whole, suppress_target=suppress_target,
        )
        mapper, units, records, ordinary = plan.mapper, plan.units, plan.records, plan.ordinary
        target, ordered, lead, history_plan = plan.target, plan.ordered, plan.lead, plan.history_plan
        if whole:
            # After the room check: `read` is false when the record chosen does not fit and nothing is read. Ids and
            # counts only: titles and the request are content.
            log_event(
                log, "private.whole_read_target", reason=plan.reason, target_record_id=plan.decided,
                read=target is not None, passages=len(plan.unit_records), records=len(set(plan.unit_records)),
                target_passages=plan.unit_records.count(plan.decided) if plan.decided else 0,
            )
        share = evidence_share(context, goal.request_text(), whole_read=True) if target else ordinary
        # The passages that must show (at least one; beside a read, the best of every large record) fit first; the
        # read takes what is left.
        passages = passages_from_units(
            ordered, records, mapper, max_tokens=share, first_max_tokens=ordinary, keep=lead, trim_first=fixed_tools,
        )
        if target:
            fallback = {
                "units": units, "records": records, "share": ordinary, "mapper": mapper, "notes": notes,
                "prefetch": prefetch_result,
            }
        _record_shown(context, prefetch_result, units, passages, mapper)
        if prefetch_result.collected_images:
            # As the ordinary prefetch does: the retrieved images ride the attachment images to the first call (a
            # multimodal model on gpu_large), beside the passages placed in the message.
            context.attachment_image_blocks = [*context.attachment_image_blocks, *prefetch_result.collected_images]
            goal.constraints.append(RETRIEVED_IMAGES_NOTE)
    context.tool_state[SHOWN_STATE_KEY] = passages
    hint = ""
    in_part = _shown_in_part(context, passages, mapper) if fixed_tools and passages and context.needs_whole_document else set()
    if in_part:
        # A list or summary request shown only parts of its documents: the passages read like an answer and are not.
        # With one clear target the server reads it (`read_whole_target`); otherwise the model is told to.
        context.tool_state[PARTIAL_EVIDENCE_STATE_KEY] = in_part
        _note_lead_coverage(context, passages, mapper)
        if target:
            context.tool_state[WHOLE_READ_TARGET_STATE_KEY] = target
        else:
            hint = WHOLE_DOCUMENT_HINT
    shown = _evidence_message(notes, passages, hint)
    if target and fallback is not None and context.tool_state.get(WHOLE_READ_TARGET_STATE_KEY):
        context.tool_state[WHOLE_READ_FALLBACK_STATE_KEY] = {**fallback, "shown": shown}
        if history_plan:
            # The history gives way for the read (`shrink_history_for_read`), never the evidence.
            context.tool_state[WHOLE_READ_HISTORY_STATE_KEY] = history_plan
    if fixed_tools:
        context.tool_state[PLACED_TOKENS_STATE_KEY] = estimate_tokens(goal.request_text()) + estimate_tokens(shown)
    if shown:
        goal.attachment_text = f"{goal.attachment_text}\n\n{shown}" if goal.attachment_text else shown
    log.debug("prefetch.private passages=%d", len(passages))


__all__ = [
    "MODE_INSTRUCTIONS",
    "TurnScopeRefused",
    "ChatSetup",
    "apply_and_read_prefetch",
    "apply_mode_instructions",
    "apply_policy_to_chat_state",
    "apply_prefetch",
    "contextual_query",
    "enrich_chat_identity",
    "fetch_available_connectors",
    "prepare_chat_state",
    "read_whole_target",
    "refuse_unreadable_scope",
    "start_prefetch",
    "with_mode_instructions",
]
