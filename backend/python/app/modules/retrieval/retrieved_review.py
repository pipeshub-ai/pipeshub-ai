"""Review of what one knowledge retrieval call returned, before anything is rendered: ``review_call``.

``edition_services.review_retrieved`` may keep only some of the records a call found, name the copy of a record to
cite, ask for a narrower second search over chosen records, and list records to disclose elsewhere. This module
holds the type it answers with, the checks on that answer and the rules for using it, so the tools that call it
(the knowledge search, the timeline search, the first-turn prefetch) only filter their own channels by what it
decided.

What a review is not shown, by design: a record with no virtual record id (an unindexed title, a pending targeted
record) has nothing to name it by and stays, and the records the first-turn prefetch adds from the graph around its hits
(``include_fk_children``) come after the review; both are still checked for the person's access like everything else.

The call is reviewed as a whole, across every channel that names a record (ranked hits, keyword hints, matches
outside the dates, matches by name only), before a reference is minted, a record is remembered or text is
rendered. The review is never allowed to ask the person anything: nothing here touches an approval, a question
or a stop for input.

Contract of ``review_call``:

- the caller takes the call's deadline (``review_deadline``) the moment everything the call found is known: that
  moment on ``review_clock`` plus the request's review budget. The review is handed the deadline and answers with
  ``(answer, completed_at)``, ``completed_at`` read from ``review_clock`` once its answer is built;
- the call waits until the deadline whatever happens, then uses an answer only when the review had finished and
  stamped it no later than the deadline. How late the caller itself wakes up decides nothing. A review still running
  at the deadline is cancelled and not waited for; ``asyncio.CancelledError`` of the caller cancels the review and
  propagates;
- every outcome (reviewed, plain, invalid, error, late, strict drop) returns at the deadline or just after it, so
  how fast a review answered or failed cannot be told from the call;
- its answer is checked as a whole, without reading anything, before anything is applied: ``keep_vrids`` are among
  the records the call found, ``requery_record_ids`` and ``disclose`` are records the call's admission admitted when
  the review asked it, and each ``cite_as`` record is the call's own or a copy the review read through
  ``ReviewAdmission.read_cited`` (admitted for its virtual record id, and its graph document read back);
- an error, a late or missing answer, an invalid answer or a budget that is not a finite number of seconds is
  *plain*: the call's own results, as they are with no review. It is counted;
- when the request is *strict* (``review_strict`` in the request's state, set before any tool runs) a failure drops
  the whole call's results and answers with a notice instead, and so do having no review budget at all and a review
  that gives no answer: a strict request always reviews, and a review it cannot use is a failed one. The request is
  then marked (``mark_review_notice_due``), so its answer carries the notice whatever the model writes
  (``with_review_notice``); so is a request whose pre-run question check failed while strict;
- a second search that fails after a valid answer keeps the answer's filter and adds the same notice; the second
  search's hits are reviewed again under a deadline of their own, taken when they are known.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import Counter
from collections.abc import (
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    MutableMapping,
    Sequence,
)
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    from app.modules.retrieval.search_admission import Admitted, SearchAdmission

logger = logging.getLogger(__name__)

#: Shown when a call's results were dropped, or a chosen record's passages are missing, because the review failed.
DEFAULT_REVIEW_NOTICE = "A document you chose could not be loaded for this answer."
#: The request-state key of the strict flag: whatever sets up the request sets it, before any tool runs.
REVIEW_STRICT_STATE_KEY = "review_strict"
#: The request-state key of the mark that the answer carries the notice (a strict request whose pre-run check failed).
REVIEW_NOTICE_DUE_STATE_KEY = "review_notice_due"
#: The request-state key records to disclose are kept under (ids, in the order the review gave them).
REVIEW_DISCLOSED_STATE_KEY = "review_disclosed"
#: What an answer may list to disclose at most.
MAX_DISCLOSED = 50
#: The most a budget may be: a larger one is not a budget the review can be padded to.
MAX_REVIEW_BUDGET_SECONDS = 60.0

_notice = DEFAULT_REVIEW_NOTICE
#: Failures counted by reason (``error``, ``timeout``, ``late``, ``invalid``, ``empty``, ``budget``, ``requery``).
_failures: Counter[str] = Counter()
# Seams for tests: the clock deadlines and stamps are on, and the wait until a deadline.
_monotonic: Callable[[], float] = time.monotonic
_sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep


def register_review_notice(text: str) -> None:
    """Replace the notice for the process (called once at startup by whatever provides the review)."""
    global _notice  # noqa: PLW0603
    _notice = text.strip() or DEFAULT_REVIEW_NOTICE


def review_notice() -> str:
    return _notice


def mark_review_notice_due(state: Any) -> None:  # noqa: ANN401 - the request's chat state, a mutable mapping
    """Mark a request so that its answer carries the notice. Nothing happens for a state that cannot be written."""
    if isinstance(state, MutableMapping):
        state[REVIEW_NOTICE_DUE_STATE_KEY] = True


def review_notice_due(state: Mapping[str, Any]) -> bool:
    """Whether this request's answer carries the notice (``mark_review_notice_due``)."""
    return state.get(REVIEW_NOTICE_DUE_STATE_KEY) is True


def with_review_notice(text: str, state: Mapping[str, Any]) -> str:
    """``text`` followed by the notice when this request's answer is due one; else ``text`` itself. An answer that
    already ends with the notice (the model repeated it) does not get it twice."""
    if not review_notice_due(state):
        return text
    notice = review_notice()
    if text.rstrip().endswith(notice):
        return text
    return f"{text.rstrip()}\n\n{notice}" if text.strip() else notice


def review_failures() -> dict[str, int]:
    """How many reviews failed, by reason, since the process started."""
    return dict(_failures)


def review_clock() -> float:
    """The clock review deadlines and answer stamps are read from: this process's monotonic clock. A review stamps
    its answer (``completed_at``) with it once the answer is built."""
    return _monotonic()


@dataclass(frozen=True)
class ReviewDeadline:
    """When the review of one call must have answered.

    ``at``: on ``review_clock``, the moment everything the call found was known plus the request's review budget
    (``budget``). None when the request reviews nothing (it has no budget) or its budget cannot be used
    (``failure`` says why).
    """

    at: float | None
    budget: float = 0.0
    failure: str | None = None


def review_deadline(context: Mapping[str, Any], known_at: float | None = None) -> ReviewDeadline:
    """The deadline of a call whose results were all known at ``known_at`` (now when not given). The caller takes it
    at that moment, before it builds anything for the review, so the time spent building is inside the deadline."""
    from app import edition_services

    known = review_clock() if known_at is None else known_at
    try:
        budget = edition_services.review_budget(context)
    except Exception:  # a budget that cannot be read is a failed review
        return ReviewDeadline(None, failure="budget")
    if budget is None:
        return ReviewDeadline(None)
    if not _is_budget(budget):
        return ReviewDeadline(None, failure="budget")
    return ReviewDeadline(known + float(budget), budget=float(budget))


def search_review_deadline(admission: SearchAdmission, known_at: float) -> ReviewDeadline:
    """The deadline of the review a search runs beside itself (``edition_services.review_search``), whose admitted
    hits were known at ``known_at``: that moment plus ``edition_services.review_search_budget``. None (no review)
    when there is no budget or it is not a number of seconds the search can wait for."""
    from app import edition_services

    try:
        budget = edition_services.review_search_budget(admission)
    except Exception:  # a budget that cannot be read: the search is not reviewed
        return ReviewDeadline(None, failure="budget")
    if budget is None:
        return ReviewDeadline(None)
    if not _is_budget(budget):
        return ReviewDeadline(None, failure="budget")
    return ReviewDeadline(known_at + float(budget), budget=float(budget))


class ReviewUnusedError(Exception):
    """A review's answer that is not used: ``reason`` says why (``timeout``, ``late``, ``error`` or ``invalid``)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _is_number(value: object) -> bool:
    """A real number of seconds: an int of any size (``math.isfinite`` would raise ``OverflowError`` on one past a
    float's range), or a finite float. Never a bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return isinstance(value, int) or math.isfinite(value)


def _is_stamp(value: object) -> bool:
    return _is_number(value)


def _forget(task: asyncio.Future[Any]) -> None:
    """Read what a review left behind once it ends, so nothing it raised is reported as never retrieved."""
    if not task.cancelled():
        task.exception()


async def wait_until(deadline: float) -> None:
    """Wait until ``deadline`` on ``review_clock`` (not at all when it has passed)."""
    remaining = deadline - _monotonic()
    if remaining > 0:
        await _sleep(remaining)


async def stamped_answer(task: asyncio.Future[Any], deadline: float) -> Any:  # noqa: ANN401 - whatever the review says
    """The answer a review running as ``task`` gave by ``deadline``.

    Waits until the deadline, whatever the review does, so the caller goes on no sooner than that. Then the answer is
    used only when the task has finished and returned ``(answer, completed_at)`` with ``completed_at`` no later than
    the deadline: an answer stamped in time counts however late the caller itself woke up, and one stamped after it
    never does. ``None`` (the review had nothing to say) needs no stamp. Raises ``ReviewUnusedError`` otherwise; a
    task still running is cancelled and never waited for. A caller cancelled while it waits cancels the task."""
    try:
        await wait_until(deadline)
        # One turn of the loop, so an answer that is already in can finish its last step; its stamp still decides.
        await _sleep(0)
    except asyncio.CancelledError:
        task.cancel()
        # A review that raises while it is cancelled is not waited for, but what it raised is read once it ends.
        task.add_done_callback(_forget)
        raise
    if not task.done():
        task.cancel()
        task.add_done_callback(_forget)
        raise ReviewUnusedError("timeout")
    if task.cancelled() or task.exception() is not None:
        raise ReviewUnusedError("error")
    value = task.result()
    if value is None:
        return None
    if not (isinstance(value, tuple) and len(value) == 2 and _is_stamp(value[1])):
        raise ReviewUnusedError("invalid")
    answer, completed_at = value
    if completed_at > deadline:
        raise ReviewUnusedError("late")
    return answer


@dataclass(frozen=True)
class RetrievalReview:
    """What a review decided about one call's results.

    ``keep_vrids``: the virtual record ids to keep out of those the call found (None keeps all of them).
    ``requery_record_ids``: records to search again, narrowed to them (empty: no second search).
    ``disclose``: records to list for the person to choose from after the answer.
    ``cite_as``: for a virtual record id, the admitted record to cite for it.
    """

    keep_vrids: frozenset[str] | None = None
    requery_record_ids: Sequence[str] = ()
    disclose: Sequence[str] = ()
    cite_as: Mapping[str, str] = field(default_factory=dict)


class ReviewAdmission:
    """What the call's searches would admit, as asked by a review (the union over the call's searches).

    Every answer is remembered, so the records a review names can be checked against the records it was told
    were admitted, without asking again. So are the graph documents of the copies a review means to cite
    (``read_cited``): the call uses only what was kept here, and reads nothing itself.
    """

    def __init__(self, admissions: Iterable[SearchAdmission], cited: Mapping[str, str]) -> None:
        # The caller's sink: a second search of the call appends its own admission to it later (``after``).
        self._sink = admissions
        self._admissions = list(admissions)
        self._vrid_of: dict[str, str] = {record_id: vrid for vrid, record_id in cited.items()}
        self._copies: dict[str, tuple[str, ...]] = {}
        self._docs: dict[str, dict[str, Any]] = {}

    async def admit(self, vrids: Iterable[str]) -> Admitted:
        """The records the call's searches admit for ``vrids``, the cited one and every copy. Raises when a
        search's graph cannot answer."""
        from app.modules.retrieval.search_admission import Admitted

        asked = list(dict.fromkeys(v for v in vrids if isinstance(v, str) and v))
        records: dict[str, str] = {}
        published: dict[str, Any] = {}
        copies: dict[str, set[str]] = {}
        for admission in self._admissions:
            answer = await admission.admit(asked)
            for vrid, record_id in answer.records.items():
                records.setdefault(vrid, record_id)
            published.update({v: p for v, p in answer.published.items() if v not in published})
            for vrid, ids in answer.copies.items():
                copies.setdefault(vrid, set()).update(ids)
        merged = {vrid: tuple(sorted(ids)) for vrid, ids in copies.items()}
        for vrid, ids in merged.items():
            self._copies[vrid] = tuple(sorted({*self._copies.get(vrid, ()), *ids}))
            for record_id in ids:
                self._vrid_of.setdefault(record_id, vrid)
        return Admitted(records=records, published=published, copies=merged)

    async def read_cited(self, context: Mapping[str, Any], chosen: Mapping[str, str]) -> None:
        """Make ready the copies a review means to cite (``cite_as``: a virtual record id to the record to cite).

        Asks the admission about each virtual record id it was not asked about yet, then reads back from the graph the
        document of each record named, which must be a copy admitted for its virtual record id, and keeps it for the
        call. The review calls this itself, inside its deadline. Raises ``ReviewInvalidError`` when a record is not
        such a copy or cannot be read, and whatever the graph raises."""
        wanted = {vrid: rid for vrid, rid in chosen.items() if isinstance(vrid, str) and isinstance(rid, str)}
        unknown = [vrid for vrid in wanted if not self.copies_of(vrid)]
        if unknown:
            await self.admit(unknown)
        if any(record_id not in self.copies_of(vrid) for vrid, record_id in wanted.items()):
            raise ReviewInvalidError("cite_as names a record that is not a copy admitted for it")
        self._docs.update(await _read_records(context, wanted))

    def after(self, cited: Mapping[str, str]) -> ReviewAdmission:
        """What only the searches the call ran after this admission was built admit (a second search's own), with
        ``cited`` the records those searches cite. None ran, or the sink was not a list: it admits nothing."""
        later = self._sink[len(self._admissions):] if isinstance(self._sink, list) else []
        return ReviewAdmission(later, cited)

    def vrid_of(self, record_id: str) -> str | None:
        """The virtual record id of a record this admission has told of, else None."""
        return self._vrid_of.get(record_id)

    def copies_of(self, vrid: str) -> tuple[str, ...]:
        return self._copies.get(vrid, ())

    def search_reviews(self) -> tuple[Any, ...]:
        """The answers of the reviews the call's searches ran beside themselves and accepted
        (``edition_services.review_search``), in the order of the searches."""
        return tuple(
            answer for admission in self._admissions
            if (answer := getattr(getattr(admission, "review", None), "answer", None)) is not None
        )

    def cited_doc(self, vrid: str, record_id: str) -> dict[str, Any] | None:
        """The graph document ``read_cited`` kept for ``record_id`` as a copy of ``vrid``, else None."""
        doc = self._docs.get(record_id)
        if doc is None or record_id not in self.copies_of(vrid) or doc.get("virtualRecordId") != vrid:
            return None
        return doc


@dataclass(frozen=True)
class RetrievedResults:
    """What a review is shown of one call: the virtual record ids each channel names, in order.

    ``ranked``: the ranked hits; ``keyword``: records the keyword (grep) search named; ``outside_dates``: matches
    the date bounds left out; ``unindexed``: matches by name only. ``cited``: the record cited for each ranked hit.
    ``admission`` answers what else the call would admit. ``allow_requery`` is false when this is the review of a
    second search's hits.
    """

    ranked: tuple[str, ...]
    admission: ReviewAdmission
    keyword: tuple[str, ...] = ()
    outside_dates: tuple[str, ...] = ()
    unindexed: tuple[str, ...] = ()
    cited: Mapping[str, str] = field(default_factory=dict)
    allow_requery: bool = True

    @property
    def vrids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.ranked, *self.keyword, *self.outside_dates, *self.unindexed)))


@dataclass(frozen=True)
class CallReview:
    """How one call's results are to be changed, after a review (the identity when ``reviewed`` is false).

    ``keep``: the virtual record ids to keep (None: all). ``cite_docs``: the graph document of the record to cite
    for a virtual record id. ``requery_vrids``: what to search again. ``dropped``: strict, and the review failed:
    the call's results are not shown. ``notice``: what to tell the person.
    """

    keep: frozenset[str] | None = None
    cite_docs: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    requery_vrids: tuple[str, ...] = ()
    dropped: bool = False
    notice: str | None = None
    budget: float = 0.0
    admission: ReviewAdmission | None = None

    def keeps(self, vrid: str | None) -> bool:
        """A record with no virtual record id is not one a review can name, and stays."""
        return self.keep is None or not vrid or vrid in self.keep


PLAIN = CallReview()


class ReviewInvalidError(Exception):
    """The review's answer is not one the call may apply."""


def hit_vrid(hit: object) -> str | None:
    """The virtual record id of a formatted search hit."""
    if not isinstance(hit, dict):
        return None
    metadata = hit.get("metadata")
    vrid = hit.get("virtual_record_id") or (metadata.get("virtualRecordId") if isinstance(metadata, dict) else None)
    return vrid if isinstance(vrid, str) and vrid else None


def record_id_of(record: object) -> str | None:
    """The id of a graph record document."""
    if isinstance(record, str):
        return record or None
    if isinstance(record, dict):
        value = record.get("_key") or record.get("id")
        return value if isinstance(value, str) and value else None
    return None


def vrids_of(items: Iterable[Any], key: Callable[[Any], str | None] = hit_vrid) -> tuple[str, ...]:
    return tuple(dict.fromkeys(vrid for item in items if (vrid := key(item))))


def keep_items(
    review: CallReview, items: Sequence[Any], key: Callable[[Any], str | None] = hit_vrid,
) -> list[Any]:
    """``items`` whose record the review keeps, in order."""
    if review.keep is None:
        return list(items)
    return [item for item in items if review.keeps(key(item))]


def with_cited_docs(review: CallReview, records: Mapping[str, Any]) -> dict[str, Any]:
    """``records`` (a virtual record id to its graph document) with the record the review chose to cite."""
    return {vrid: review.cite_docs.get(vrid, record) for vrid, record in records.items() if review.keeps(vrid)}


def dropped_result(review: CallReview) -> str:
    """The tool's answer when a strict request's review failed: the notice, in the shape of an empty search."""
    import json

    return json.dumps({
        "status": "success", "message": review.notice or review_notice(), "results": [], "result_count": 0,
    })


def reviewing(context: Mapping[str, Any]) -> bool:
    """Whether this request reviews retrieved results at all: a strict request always does, any other when
    ``edition_services.review_budget`` gives the review one."""
    from app import edition_services

    if context.get(REVIEW_STRICT_STATE_KEY):
        return True
    try:
        return edition_services.review_budget(context) is not None
    except Exception:
        return True


def _is_budget(value: object) -> bool:
    """Whether ``value`` is a number of seconds a review can be given and padded to."""
    return _is_number(value) and 0 <= value <= MAX_REVIEW_BUDGET_SECONDS


def _count(reason: str, call_id: str) -> None:
    _failures[reason] += 1
    logger.warning("retrieval_review.unavailable reason=%s call=%s", reason, call_id)


def _failed(context: Mapping[str, Any], review: CallReview) -> CallReview:
    """``review`` when the request is not strict; else the call's results dropped, and the request marked so that
    its answer carries the notice whatever the model writes."""
    if context.get(REVIEW_STRICT_STATE_KEY):
        mark_review_notice_due(context)
        return CallReview(dropped=True, notice=review_notice(), budget=review.budget)
    return review


async def review_call(
    context: Mapping[str, Any],
    call_id: str,
    results: RetrievedResults,
    deadline: ReviewDeadline,
    *,
    records: Mapping[str, Any] | None = None,
) -> CallReview:
    """Review ``results`` and say how the call's channels are to be filtered (see the module text).

    ``deadline``: what ``review_deadline`` gave when the call's results were known. ``records``: the graph documents
    of the ranked hits by virtual record id (the record each cites). Never raises but for cancellation.
    """
    from app import edition_services

    if deadline.failure is not None:
        _count(deadline.failure, call_id)
        return _failed(context, PLAIN)
    if deadline.at is None:
        if context.get(REVIEW_STRICT_STATE_KEY):  # a strict request always reviews: no review to run is a failed one
            _count("budget", call_id)
        return _failed(context, PLAIN)
    plain = CallReview(budget=deadline.budget)
    task = spawn_in_request(
        _asked(edition_services.review_retrieved, context, call_id, results, deadline.at), name="retrieval.review",
    )
    try:
        answer = await stamped_answer(task, deadline.at)
        if answer is None:
            if context.get(REVIEW_STRICT_STATE_KEY):  # no answer is no review, and a strict request needs one
                _count("empty", call_id)
                return _failed(context, plain)
            return plain
        return _checked(context, answer, results, records or {}, deadline.budget)
    except ReviewUnusedError as unused:
        _count(unused.reason, call_id)
    except ReviewInvalidError:
        _count("invalid", call_id)
    return _failed(context, plain)


async def _asked(review: Callable[..., Awaitable[Any]], *args: Any) -> Any:  # noqa: ANN401 - the seam's answer
    """Calls ``review`` with ``args``: a coroutine of its own, so a review that raises before it awaits anything still
    fails inside its task."""
    return await review(*args)


def _checked(
    context: Mapping[str, Any],
    answer: object,
    results: RetrievedResults,
    records: Mapping[str, Any],
    budget: float,
) -> CallReview:
    """``answer`` as a ``CallReview``, once all of it is valid. Reads nothing: every record it names is checked
    against what the call found and what the admission was told. Nothing is applied before this returns."""
    if not isinstance(answer, RetrievalReview):
        raise ReviewInvalidError("not a review")
    present = set(results.vrids)
    admission = results.admission
    keep = answer.keep_vrids
    if keep is not None:
        if not isinstance(keep, (set, frozenset, list, tuple)) or not all(isinstance(v, str) for v in keep):
            raise ReviewInvalidError("keep")
        keep = frozenset(keep)
        if not keep <= present:
            raise ReviewInvalidError("keep names a record the call did not find")
    requery = _strings(answer.requery_record_ids, "requery")
    if requery and not results.allow_requery:
        raise ReviewInvalidError("requery of a second search")
    disclose = _strings(answer.disclose, "disclose")
    if len(disclose) > MAX_DISCLOSED:
        raise ReviewInvalidError("disclose is too long")
    requery_vrids: list[str] = []
    for record_id in requery:
        vrid = admission.vrid_of(record_id)
        if vrid is None:
            raise ReviewInvalidError("requery names a record that was not admitted")
        requery_vrids.append(vrid)
    if any(admission.vrid_of(record_id) is None for record_id in disclose):
        raise ReviewInvalidError("disclose names a record that was not admitted")
    cite_as = answer.cite_as
    if not isinstance(cite_as, Mapping):
        raise ReviewInvalidError("cite_as")
    cite_docs: dict[str, dict[str, Any]] = {}
    for vrid, record_id in cite_as.items():
        if not isinstance(vrid, str) or not isinstance(record_id, str) or vrid not in present:
            raise ReviewInvalidError("cite_as")
        if record_id_of(records.get(vrid)) == record_id:
            # Kept although the call cites it already: a call holding other copies too (a timeline's periods) cites it everywhere.
            cite_docs[vrid] = records[vrid]
            continue
        doc = admission.cited_doc(vrid, record_id)
        if doc is None:
            raise ReviewInvalidError("cite_as names a record the review did not read as a copy admitted for it")
        cite_docs[vrid] = doc
    # Everything checked: only now does anything take effect.
    if disclose and isinstance(context, dict):
        context[REVIEW_DISCLOSED_STATE_KEY] = tuple(dict.fromkeys(disclose))
    return CallReview(
        keep=keep, cite_docs=cite_docs, requery_vrids=tuple(dict.fromkeys(requery_vrids)), budget=budget,
        admission=admission,
    )


def _strings(value: object, what: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set, frozenset)):
        raise ReviewInvalidError(what)
    if not all(isinstance(item, str) and item for item in value):
        raise ReviewInvalidError(what)
    return tuple(dict.fromkeys(value))


async def _read_records(context: Mapping[str, Any], wanted: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    """The graph document of each record in ``wanted`` (a virtual record id to a record id), by record id, read in
    the org the request is bound to. Raises when a document is not the record named, for its virtual record id."""
    if not wanted:
        return {}
    graph_provider = context.get("graph_provider")
    if graph_provider is None:
        raise ReviewInvalidError("no graph to read the chosen records from")
    from app.core.org_context import bound_org_id

    # The org the request is bound to, never one a state or payload names; none bound: the choice cannot be checked.
    org_id = bound_org_id()
    if not org_id:
        raise ReviewInvalidError("no org bound to read the chosen records in")
    fetched = await graph_provider.get_records_by_record_ids(
        list(dict.fromkeys(wanted.values())), org_id, raise_on_error=True,
    )
    by_id = {record_id_of(doc): doc for doc in fetched or [] if isinstance(doc, dict)}
    docs: dict[str, dict[str, Any]] = {}
    for vrid, record_id in wanted.items():
        doc = by_id.get(record_id)
        if doc is None or doc.get("virtualRecordId") != vrid:
            raise ReviewInvalidError("a chosen record could not be read")
        docs[record_id] = doc
    from app.utils.chat_helpers import attach_connector_instance_names

    await attach_connector_instance_names(graph_provider, docs.values(), _sources(context))
    return await _with_viewer_links(context, graph_provider, org_id, docs)


async def _with_viewer_links(
    context: Mapping[str, Any], graph_provider: Any, org_id: str, docs: dict[str, dict[str, Any]],  # noqa: ANN401
) -> dict[str, dict[str, Any]]:
    """``docs`` with a shared mailbox's link holding the viewer's own address, as the search fills it for its hits: the
    graph stores a placeholder there. A viewer that cannot be read leaves the placeholder, which no link shows."""
    from app.models.entities import substitute_user_email
    from app.utils.pattern_match import _viewer_email_for
    from app.utils.record_access import knowledge_user_id_of

    user_id = knowledge_user_id_of(context)
    if not user_id:
        return docs
    email = await _viewer_email_for(docs.values(), graph_provider, user_id, org_id, logger)
    if not email:
        return docs
    return {
        record_id: (
            {**doc, "webUrl": substitute_user_email(doc["webUrl"], email, doc.get("connectorName"))}
            if doc.get("webUrl") else doc
        )
        for record_id, doc in docs.items()
    }


def _sources(context: Mapping[str, Any]) -> Mapping[str, Iterable[str]] | None:
    from app.modules.retrieval.selection_scope import connection_sources_of

    return connection_sources_of(context.get("filters"))


@dataclass(frozen=True)
class Requeried:
    """A second search's hits, reviewed. ``called`` is false when there was nothing to search. ``cited``: the copies
    its own review chose to cite, by virtual record id (also in ``records``). ``withheld``: the virtual record ids of
    its hits that its review left out (all of them when that review failed a strict request)."""

    hits: list[dict[str, Any]] = field(default_factory=list)
    records: dict[str, Any] = field(default_factory=dict)
    notice: str | None = None
    called: bool = False
    cited: dict[str, Any] = field(default_factory=dict)
    withheld: frozenset[str] = frozenset()


async def requery_chosen(
    context: Mapping[str, Any],
    call_id: str,
    review: CallReview,
    fetch: Callable[[list[str]], Awaitable[tuple[list[dict[str, Any]], dict[str, Any]]]],
    *,
    narrowing: Iterable[str] | None,
) -> Requeried:
    """Search again, narrowed to the records the review chose, when it asked for that.

    The narrowed set is intersected with the call's own narrowing (``narrowing``; None does not narrow), never
    replacing it, and an empty set means no second search at all. ``fetch(vrids)`` runs the call's own search
    inside those ids, with the call's filters and bounds, and returns its hits and the documents of their records.
    The hits are kept to the chosen records and reviewed again, once, under a deadline taken when they are known
    (the first review's budget from then); every outcome waits for it. A failure of the second search keeps the
    first review's filter, adds the notice and marks the request so that its answer carries it too.
    """
    allowed = None if narrowing is None else set(narrowing)
    vrids = [vrid for vrid in review.requery_vrids if allowed is None or vrid in allowed]
    if not vrids:
        return Requeried()
    try:
        hits, records = await fetch(vrids)
        failed = False
    except Exception:  # the first review's filter stays; the chosen records' passages are missing
        hits, records, failed = [], {}, True
    # The second search's results are known now: whatever follows answers at this moment plus the budget.
    deadline = ReviewDeadline(review_clock() + review.budget, budget=review.budget)
    if failed:
        _count("requery", call_id)
        mark_review_notice_due(context)
        await wait_until(deadline.at)
        return Requeried(notice=review.notice or review_notice(), called=True)
    chosen = set(vrids)
    hits = [hit for hit in hits if hit_vrid(hit) in chosen]
    records = {vrid: record for vrid, record in records.items() if vrid in chosen}
    if review.admission is None or not hits:
        await wait_until(deadline.at)
        return Requeried(hits=hits, records=records, called=True)
    cited = {vrid: rid for vrid, record in records.items() if (rid := record_id_of(record))}
    second = await review_call(
        context, call_id,
        RetrievedResults(
            ranked=vrids_of(hits), admission=review.admission.after(cited), cited=cited, allow_requery=False,
        ),
        deadline,
        records=records,
    )
    found = vrids_of(hits)
    if second.dropped:
        return Requeried(notice=second.notice, called=True, withheld=frozenset(found))
    kept = with_cited_docs(second, records)
    return Requeried(
        hits=keep_items(second, hits), records=kept, called=True,
        cited={vrid: doc for vrid, doc in second.cite_docs.items() if vrid in kept},
        withheld=frozenset(v for v in found if not second.keeps(v)),
    )


def withheld_by(review: CallReview, found: Iterable[str], again: Requeried) -> frozenset[str]:
    """What the call must not name anywhere, not even inside a kept record's header (a parent, a relation, a link, a
    related table): the records of ``found`` the review left out, but for those its second search's review accepted,
    and the second search's hits that review left out."""
    accepted = set(vrids_of(again.hits))
    return frozenset({v for v in found if not review.keeps(v) and v not in accepted} | again.withheld)


def merge_requeried(
    hits: list[dict[str, Any]], records: dict[str, Any], again: Requeried,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """``hits`` and ``records`` with a second search's added: a hit already there is not repeated, and a
    record already there keeps its place and its copy, unless the second review chose another to cite."""
    def key(hit: dict[str, Any]) -> tuple[Any, Any, Any]:
        metadata = hit.get("metadata") if isinstance(hit.get("metadata"), dict) else {}
        block = hit.get("block_index", metadata.get("blockNum"))
        return hit_vrid(hit), block, hit.get("content") if block is None else None

    seen = {key(hit) for hit in hits}
    added = [hit for hit in again.hits if key(hit) not in seen]
    new = {vrid: record for vrid, record in again.records.items() if vrid not in records}
    return [*hits, *added], {**records, **new, **again.cited}


__all__ = [
    "DEFAULT_REVIEW_NOTICE",
    "MAX_DISCLOSED",
    "PLAIN",
    "REVIEW_DISCLOSED_STATE_KEY",
    "REVIEW_NOTICE_DUE_STATE_KEY",
    "REVIEW_STRICT_STATE_KEY",
    "CallReview",
    "RetrievalReview",
    "RetrievedResults",
    "Requeried",
    "ReviewAdmission",
    "ReviewDeadline",
    "ReviewInvalidError",
    "ReviewUnusedError",
    "dropped_result",
    "hit_vrid",
    "keep_items",
    "mark_review_notice_due",
    "merge_requeried",
    "record_id_of",
    "register_review_notice",
    "requery_chosen",
    "review_call",
    "review_clock",
    "review_deadline",
    "review_failures",
    "search_review_deadline",
    "review_notice",
    "review_notice_due",
    "reviewing",
    "stamped_answer",
    "vrids_of",
    "wait_until",
    "with_cited_docs",
    "with_review_notice",
    "withheld_by",
]
