"""The question put to the person before a turn runs, when ``edition_services.pre_run_questions`` supplies one.

Both engines ask through here: the streamed turn (``stream_bridge``) and the durable run's pre-run step
(``app.harness.assembly.pre_run_questions``). Nothing has run when the question is asked, so no tool can have
had an effect and the turn costs no model call.

The check never decides the turn: whatever goes wrong with it (an error, an answer given after its deadline, a
question that is malformed, longer than one, or offers a record the request did not admit) asks nothing and the turn
runs as it would have. It runs under the same deadline contract as a review of retrieved results
(``retrieved_review.stamped_answer``): the deadline is the moment the check's inputs are known plus
``pre_run_questions_budget`` seconds and is handed to the check, which answers ``(questions, completed_at)``; the
turn waits until the deadline whatever happens and uses a question only when it was stamped by then, so how long the
check took says nothing about what it found. A check still running then is cancelled and never waited for; a
cancelled turn cancels its check. The question is checked against the records the check's own search admitted and
those of the prefetch, without reading anything. A budget of zero (the default) skips the check altogether.

When the request is strict (``review_strict``) and the check fails, the request is marked (``mark_review_notice_due``)
so that its answer carries the same notice a failed review does; a request that is not strict is left as it was.

The check may run one knowledge search of its own (``PreRunContext.search``): the same call, with the same
scope, connectors, selection and caller, as the knowledge-search tool makes, so it admits what that tool would
admit. The records it returned, and those of the turn's own prefetch, are the only ones a question may offer.

A question holds no text taken from a record: it is stored, shown to whoever reads the chat later and sent to later
models, and a reader may lose a record it offered. So its text is ``RECORD_CHOICE_QUESTION``, its options are named
"Option N" by their place, and it carries no other text (no header or description); the views name each option from
its record id for the reader, if at all.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.utils.logging_fields import log_event

# Held here, not in ``card_answers``: the idle worker imports this module and must not load the agent loop.
#: The one question a card of records asks, as it is stored and shown: it names no record.
RECORD_CHOICE_QUESTION = "Several documents match. Which one should I use?"


def record_option_label(number: int) -> str:
    """An option of a card of records, by its place on the card (1-based)."""
    return f"Option {number}"


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping

    from app.agents.agent_loop.context import AgentContext
    from app.agents.chat_modes.prefetch import PrefetchResult

logger = logging.getLogger(__name__)

#: The slot (``pre_run.<key>``) a durable run keeps the question in.
PRE_RUN_QUESTIONS_KEY = "questions"
#: Searches one check may run.
MAX_PRE_RUN_SEARCHES = 1
#: Questions one check may ask.
MAX_PRE_RUN_QUESTIONS = 1
#: The fields a question may have, and an option: nothing else, so no other text can come with them.
_QUESTION_FIELDS = frozenset({"question", "options", "multiSelect"})
_OPTION_FIELDS = frozenset({"id", "label", "recordId", "kind"})


class InvalidQuestions(ValueError):
    """What a check returned is not a question this request may ask."""


def record_ids_in_search(response: Mapping[str, Any] | None) -> set[str]:
    """The ids of the records a ``search_with_filters`` response admitted."""
    ids: set[str] = set()
    if not isinstance(response, dict):
        return ids
    for hit in response.get("searchResults") or ():
        record_id = (hit.get("metadata") or {}).get("recordId") if isinstance(hit, dict) else None
        if isinstance(record_id, str) and record_id:
            ids.add(record_id)
    for record in (response.get("virtual_to_record_map") or {}).values():
        record_id = (record.get("_key") or record.get("id")) if isinstance(record, dict) else None
        if isinstance(record_id, str) and record_id:
            ids.add(record_id)
    return ids


def record_ids_in_prefetch(prefetch_result: PrefetchResult | None) -> set[str]:
    """The ids of the records a turn's prefetch holds."""
    if prefetch_result is None:
        return set()
    ids: set[str] = set()
    for record in (*prefetch_result.tool_records, *prefetch_result.virtual_record_id_to_result.values()):
        record_id = (record.get("id") or record.get("_key")) if isinstance(record, dict) else None
        if isinstance(record_id, str) and record_id:
            ids.add(record_id)
    return ids


class PreRunSearch:
    """The one knowledge search a pre-run check may run, built like the knowledge-search tool's: the request's
    scope (``search_scope``), its strict-scope and entity filters, the tool's limit for that scope and the
    caller of a service account's request. Remembers the records it admitted."""

    def __init__(self, state: Mapping[str, Any], query: str) -> None:
        self._state = state
        self._query = query
        self._calls = 0
        self.admitted: set[str] = set()

    async def __call__(self, query: str | None = None) -> dict[str, Any]:
        if self._calls >= MAX_PRE_RUN_SEARCHES:
            raise RuntimeError("a pre-run check runs at most %d search" % MAX_PRE_RUN_SEARCHES)
        self._calls += 1
        from app.agents.actions.knowledge_graph.ops.scope import (
            STRICT_SCOPE_FILTER_KEY,
            search_scope,
        )
        from app.agents.actions.knowledge_graph.ops.search import (
            _MAX_RETRIEVAL_SOURCES_DIVISOR,
        )
        from app.core.org_context import bound_org_id
        from app.harness.knowledge.caller import caller_user_id_of
        from app.modules.retrieval.turn_filters import token_user_id_of
        from app.utils.record_access import knowledge_user_id_of

        state = self._state
        retrieval_service = state.get("retrieval_service")
        if retrieval_service is None:
            raise RuntimeError("no retrieval service for this request")
        # The org the request is bound to, never one a state or payload names; none bound: no search.
        org_id = bound_org_id()
        if not org_id:
            raise RuntimeError("no org bound to this request")
        agent_filters = state.get("filters", {}) or {}
        scope = search_scope(state)  # type: ignore[arg-type]
        sources = len(scope.app_ids) + len(scope.kb_ids)
        limit = 50 if sources <= 1 else 100 // min(sources, _MAX_RETRIEVAL_SOURCES_DIVISOR)
        filter_groups: dict[str, Any] = scope.to_filter_groups()
        if agent_filters.get(STRICT_SCOPE_FILTER_KEY):
            filter_groups[STRICT_SCOPE_FILTER_KEY] = True
        if agent_filters.get("entityFilters"):
            filter_groups["entityFilters"] = agent_filters["entityFilters"]
        question = self._query if query is None else query
        response = await retrieval_service.search_with_filters(
            queries=[question],
            org_id=org_id,
            user_id=knowledge_user_id_of(state),
            limit=limit,
            filter_groups=filter_groups,
            time_range=None,
            virtual_record_ids_from_tool=None,
            caller_user_id=caller_user_id_of(state.get("user_info")),
            people_self_user_id=token_user_id_of(state),
            evidence_for=question,
        )
        self.admitted |= record_ids_in_search(response)
        return response


@dataclass(frozen=True)
class PreRunContext:
    """What ``edition_services.pre_run_questions`` is given: the request, the person's message and the one
    search it may run."""

    request: AgentContext
    query: str
    search: Callable[[str | None], Awaitable[dict[str, Any]]]


def validated_questions(raw: object, admitted: Iterable[str]) -> list[dict[str, Any]] | None:
    """The question a check returned, copied; ``None`` when it asked none. Raises ``InvalidQuestions`` for more than
    one question, a question that does not build a card, an option that is not one of ``admitted`` (each option
    then names its record: ``recordId`` is its id), or any text but the neutral one: the question is
    ``RECORD_CHOICE_QUESTION``, option N is labelled ``record_option_label(N)`` and nothing else is set."""
    from app.agents.actions.internal_tools.intrim_tools import supplied_question_payload

    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise InvalidQuestions("questions are a list")
    if not raw:
        return None
    if len(raw) > MAX_PRE_RUN_QUESTIONS:
        raise InvalidQuestions("more than one question")
    question = raw[0]
    if not isinstance(question, dict):
        raise InvalidQuestions("a question is a mapping")
    options = question.get("options")
    if not isinstance(options, list) or not all(isinstance(o, dict) for o in options):
        raise InvalidQuestions("options are a list of mappings")
    # Every field is listed, so a text that could name a record has nowhere to go.
    if not set(question) <= _QUESTION_FIELDS or question.get("question") != RECORD_CHOICE_QUESTION:
        raise InvalidQuestions("a question holds text other than the template")
    if "multiSelect" in question and not isinstance(question["multiSelect"], bool):
        raise InvalidQuestions("multiSelect is not a boolean")
    for number, option in enumerate(options, 1):
        if not set(option) <= _OPTION_FIELDS or option.get("label") != record_option_label(number):
            raise InvalidQuestions("an option holds text other than its number")
    try:
        copy = json.loads(json.dumps(question))
        supplied_question_payload("", [copy])
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise InvalidQuestions("not a card") from exc
    known = set(admitted)
    if any(option["id"] not in known for option in copy["options"]):
        raise InvalidQuestions("an option is not an admitted record")
    # An option is a record, and the reader's own access to it decides whether the card shows it (the card names it by
    # ``recordId``): one that names another record than its id would be filtered by the wrong one.
    for option in copy["options"]:
        if option.setdefault("recordId", option["id"]) != option["id"]:
            raise InvalidQuestions("an option names a record other than its id")
    return [copy]


def may_ask_before_run(request: AgentContext, query: str) -> bool:
    """Whether the turn may open with a card: someone is in the chat to answer, the request has cards left
    (``MAX_CARDS_PER_REQUEST``) and the message is not itself the answer to a card: a tapped or typed reply the
    factory took as one, or the answer to an approval, which resumes the call it stopped on."""
    from app.agents.agent_loop.factory import (
        cards_in_request,
        is_ask_user_question_resume_query,
    )
    from app.agents.agent_loop.hooks.ask_user_question import MAX_CARDS_PER_REQUEST
    from app.agents.agent_loop.tool_approvals import RESUMING

    state = request.tool_state
    if not request.has_ui_client or is_ask_user_question_resume_query(query):
        return False
    if state.get("ask_user_question_resume") or state.get(RESUMING):
        return False
    return cards_in_request(request.previous_conversations) < MAX_CARDS_PER_REQUEST


def questions_budget_for(request: AgentContext) -> float:
    """The seconds a check may take for this request: the budget the seam gives, or 0 (no check) when there is none,
    it cannot be read or it is not a positive finite number."""
    from app import edition_services

    try:
        budget = float(edition_services.pre_run_questions_budget(request))
    except Exception as exc:
        log_event(logger, "pre_run_questions.budget_unreadable", level=logging.WARNING, error_type=type(exc).__name__)
        return 0.0
    return budget if math.isfinite(budget) and budget > 0 else 0.0


def _note_failure(request: AgentContext) -> None:
    """A failed check in a strict request: its answer carries the notice."""
    from app.modules.retrieval.retrieved_review import (
        REVIEW_STRICT_STATE_KEY,
        mark_review_notice_due,
    )

    state = request.tool_state
    if state.get(REVIEW_STRICT_STATE_KEY):
        mark_review_notice_due(state)


async def pre_run_question(
    request: AgentContext,
    query: str,
    prefetch_result: PrefetchResult | None,
    *,
    budget: float | None = None,
    known_at: float | None = None,
) -> list[dict[str, Any]] | None:
    """The question to ask before the turn runs, or ``None`` to run it. See the module text for what a check
    may not do. ``known_at``: when the check's inputs were known, on ``retrieved_review.review_clock`` (now when not
    given); the deadline counts from it."""
    from app.core.org_context import spawn_in_request
    from app.modules.retrieval.retrieved_review import (
        ReviewUnusedError,
        review_clock,
        stamped_answer,
    )

    budget = questions_budget_for(request) if budget is None else budget
    if budget <= 0:
        return None
    deadline = (review_clock() if known_at is None else known_at) + budget
    search = PreRunSearch(request.tool_state, query)
    context = PreRunContext(request=request, query=query, search=search)
    task = spawn_in_request(_checked_by_edition(context, prefetch_result, deadline), name="pre_run.check")
    questions: list[dict[str, Any]] | None = None
    reason: str | None = None
    try:
        raw = await stamped_answer(task, deadline)
        # What the check's search admitted is read as it stood when the check answered: nothing is asked again.
        questions = validated_questions(raw, search.admitted | record_ids_in_prefetch(prefetch_result))
    except ReviewUnusedError as unused:
        reason = unused.reason
    except InvalidQuestions:
        reason = "invalid"
    if reason is not None:
        questions = None
        # No text: an error can quote the person's message, a question the records' names.
        log_event(logger, "pre_run_questions.failed", level=logging.WARNING, reason=reason)
        _note_failure(request)
    return questions


async def _checked_by_edition(
    context: PreRunContext, prefetch_result: PrefetchResult | None, deadline: float,
) -> Any:  # noqa: ANN401 - the check's stamped answer
    from app import edition_services

    return await edition_services.pre_run_questions(context, prefetch_result, deadline)


__all__ = [
    "InvalidQuestions",
    "PRE_RUN_QUESTIONS_KEY",
    "PreRunContext",
    "PreRunSearch",
    "RECORD_CHOICE_QUESTION",
    "questions_budget_for",
    "may_ask_before_run",
    "pre_run_question",
    "validated_questions",
]
