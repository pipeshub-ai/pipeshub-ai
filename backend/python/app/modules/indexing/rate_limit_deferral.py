"""Put a record back in line when its source rate-limits the content fetch.

A connector's stream answers 429 with a ``Retry-After`` when the source (or
the connector's own quota reserve) will not serve the record yet. Retrying it
a few times within seconds, and then failing it, loses a record the source
would serve after its reset. Waiting it out inside the consumer would hold a
worker slot for up to an hour and stall every other connector behind it.

So the record handler acknowledges the event as handled and leaves the record
QUEUED with ``retryNotBefore``. Nothing on the broker then holds it, and no
failed attempt is counted. The stranded-record sweep in ``indexing_main``
re-sends it once that time has passed, skipping the minimum age and back-off
it applies to lost events, since it knows exactly why this one is waiting.

``rateLimitedSince`` is when this run of waits began. A wait that would end
more than ``INDEXING_RATE_LIMIT_MAX_DEFER_SECONDS`` (24h) after it ends the
record FAILED instead, so no record waits for ever. The default is a day
because the limits indexing meets reset well inside one (GitHub's primary
window is an hour, secondary limits a minute or so; a daily API quota is the
longest common one).

A record still refused after a day is not waiting on a reset: something is
spending the quota as fast as it comes back. On a large first sync that is
usually the connector's own backlog, the other records ahead of it using each
window's quota as it opens, so the connector keeps indexing while this record
keeps missing out. The record handler tells the two apart before failing one:
if a record of the same connector finished indexing during the wait, the
record is only waiting its turn, and its run of waits starts again
(``new_run``). Only a record whose connector got nothing indexed for the whole
allowance ends FAILED.

A 429 the connector marks as settling (``SOURCE_WAIT_HEADER``) takes the same
QUEUED wait, but it is not a rate limit: the record waits for something at the
source to settle (a setting just changed). It says so in the connector's own
words, is counted apart, and its run of waits is never started again: the
day counts from the record's own first wait, whatever else of its connector is
indexed meanwhile.
"""

from __future__ import annotations

import math
import random
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tenacity import RetryError

from app.config.constants.arangodb import ProgressStatus
from app.config.constants.http_status_code import HttpStatusCode
from app.modules.indexing.record_diagnostics import WriteKind
from app.modules.indexing.record_diagnostics import reference as run_reference
from app.utils.api_call import ApiCallError

if TYPE_CHECKING:
    import logging
    from collections.abc import Iterator, Mapping

RETRY_NOT_BEFORE_FIELD = "retryNotBefore"
# True while a rate-limit wait is pending on the record: written with the wait, removed when it is acted on. The sweep's index of waiting-out records is keyed on it.
DEFERRAL_PENDING_FIELD = "deferralPending"
RATE_LIMITED_SINCE_FIELD = "rateLimitedSince"
# A record handed back to the broker for a wait (a model provider's rate limit): the time the broker's delayed message
# fires. The recovery scans leave the record alone until then. ``processingStartedAt`` stays the time processing really
# began; nothing is dated into the future.
DEFERRED_UNTIL_FIELD = "deferredUntilMs"
# When (ms) a record was first handed back for a model provider's rate limit: set once, never moved. The wall time since then is
# what ``RATE_LIMIT_MAX_WAIT_S`` bounds, whatever the waits were (a Retry-After of 1 s cannot go on for ever).
RATE_LIMITED_SINCE_MS_FIELD = "rateLimitedSinceMs"

# A Retry-After of 0 still has to land after the queue time it is written
# with, or the sweep could not tell the wait from an old one.
_MIN_WAIT_MS = 1000


@dataclass(frozen=True)
class DeferralPlan:
    not_before_ms: int
    since_ms: int
    give_up: bool


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _causes(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        # make_api_call's tenacity wrapper does not re-raise, so a 429 that was
        # retried arrives wrapped.
        if isinstance(current, RetryError) and current.last_attempt.failed:
            pending.append(current.last_attempt.exception())
        pending.extend((current.__cause__, current.__context__))


def rate_limit_retry_after(exc: BaseException) -> float | None:
    """Seconds the source asked us to wait, when ``exc`` is a 429 that said."""
    for cause in _causes(exc):
        if (
            isinstance(cause, ApiCallError)
            and cause.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
            and cause.retry_after_seconds is not None
        ):
            return max(0.0, float(cause.retry_after_seconds))
    return None


def source_settling(exc: BaseException) -> str | None:
    """What the record waits for, in the connector's words, when ``exc`` is a 429 that said the source is settling
    (``SOURCE_WAIT_HEADER``); None for any other answer."""
    for cause in _causes(exc):
        if isinstance(cause, ApiCallError) and cause.settling:
            return cause.source_reason or "The source is settling."
    return None


def connector_pause_requested(exc: BaseException) -> bool:
    """Whether the 429 said its wait holds for every record of the connector (``SOURCE_PAUSED_SCOPE_HEADER``)."""
    return any(isinstance(cause, ApiCallError) and cause.connector_paused for cause in _causes(exc))


# The longest one answer pauses a whole connector: an hourly window plus a minute of
# clock skew. A wrong or huge Retry-After cannot stall every record of a connector for
# longer; the record that carried it still waits its full Retry-After.
MAX_CONNECTOR_PAUSE_S = 3660.0


class ConnectorPauseGate:
    """Connectors whose source said none of their records can be served before a time.

    A record of a paused connector is put back in line without a fetch, so a spent
    quota costs one refused fetch per worker, not one per queued record. Kept in
    memory: after a restart each worker learns the pause again from one refusal, and
    the records already waiting are in the store. Entries whose time has passed are
    dropped as they are read.
    """

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._until_ms: dict[str, int] = {}
        self._held: dict[str, int] = {}
        # The consumers' worker threads share one record handler.
        self._lock = threading.Lock()

    def hold(self, connector_id: str, now_ms: int) -> float | None:
        """Seconds the connector stays paused; None when it is not paused."""
        with self._lock:
            until = self._until_ms.get(connector_id)
            if until is None:
                return None
            if until <= now_ms:
                self._end(connector_id)
                return None
            return (until - now_ms) / 1000

    def count_held(self, connector_id: str) -> None:
        """Count a record the pause put back in line, once it is stored waiting."""
        with self._lock:
            if connector_id in self._until_ms:
                self._held[connector_id] = self._held.get(connector_id, 0) + 1

    def pause(self, connector_id: str, retry_after_s: float, now_ms: int) -> None:
        """Pause the connector for ``retry_after_s`` (capped), never shortening a pause in force."""
        until = now_ms + math.ceil(min(max(0.0, retry_after_s), MAX_CONNECTOR_PAUSE_S) * 1000)
        with self._lock:
            current = self._until_ms.get(connector_id)
            if current is not None and current > now_ms:
                self._until_ms[connector_id] = max(current, until)
                return
            if current is not None:
                self._end(connector_id)
            self._until_ms[connector_id] = until
        self._logger.info(
            "Connector %s is paused by its source until %s: its records are put back in line "
            "until then without being fetched",
            connector_id, until,
        )

    def _end(self, connector_id: str) -> None:
        until = self._until_ms.pop(connector_id, None)
        held = self._held.pop(connector_id, 0)
        if held:
            self._logger.info(
                "Connector %s was paused by its source until %s; %d record(s) were put back in line meanwhile",
                connector_id, until, held,
            )


def is_deferred_until_later(record: Mapping[str, object], now_ms: float) -> bool:
    """Whether the record was handed back for a wait that is not over yet (``deferredUntilMs`` in the future)."""
    until = _number(record.get(DEFERRED_UNTIL_FIELD))
    return until is not None and until > now_ms


def handback_wait_ms(wait_s: float) -> int:
    """How long a hand-back's deferral lasts: the wait in milliseconds, at least ``_MIN_WAIT_MS``."""
    return max(_MIN_WAIT_MS, math.ceil(wait_s * 1000))


HANDBACK_BACKOFF_FIRST_S = 30.0
HANDBACK_MAX_S = 3600.0


def handback_delay_s(wait_s: float, since_ms: int | None, now_ms: int, *, rng: random.Random | None = None) -> float:
    """How long the record's next rate-limit hand-back lasts: at least ``clamp(max(Retry-After, 30 s x 2^(n-1)), 30 s, 3600 s)``
    for its n-th hand-back, plus up to 10 % jitter (never past an hour). A provider answering ``Retry-After: 1`` is then
    called about fourteen times per record over six hours (30, 60, 120 ... 3600 s), not about twenty thousand.

    ``n`` is read from the time since the first hand-back (the field that bounds them), so no counter is stored: after k
    hand-backs of pure backoff that time is 30 x (2^k - 1) s, so ``n = 1 + floor(log2(elapsed / 30 + 1))``. Longer
    Retry-After waits only make the elapsed time, and so ``n``, grow faster.
    """
    elapsed_s = max(0.0, (now_ms - since_ms) / 1000.0) if since_ms else 0.0
    n = 1 + int(math.log2(elapsed_s / HANDBACK_BACKOFF_FIRST_S + 1.0))
    backoff = HANDBACK_BACKOFF_FIRST_S * 2 ** (n - 1)
    delay = min(HANDBACK_MAX_S, max(HANDBACK_BACKOFF_FIRST_S, wait_s, backoff))
    return min(HANDBACK_MAX_S, delay * (1.0 + (rng or random).uniform(0.0, 0.1)))


def provider_rate_limit_wait(exc: BaseException) -> float | None:
    """Seconds a model provider asked us to wait when ``exc`` (or a cause) is its rate limit past the call's allowance
    (``RateLimited``, ``EmbeddingRateLimited``: marked ``rate_limited``); None otherwise. Never longer than the clamp the
    error already applies."""
    for cause in _causes(exc):
        wait = getattr(cause, "retry_after", None)
        if getattr(cause, "rate_limited", False) is True and isinstance(wait, (int, float)) and not isinstance(wait, bool):
            return max(0.0, float(wait)) if math.isfinite(float(wait)) else None
    # The model gateway refused for budget: it names no wait, so the hand-back's own growing backoff sets it, bounded by
    # the same total as a rate limit.
    from app.services.messaging.error_classifier import is_budget_refusal

    if is_budget_refusal(exc):
        return 0.0
    return None


def provider_refusal_wait(exc: BaseException) -> float | None:
    """Seconds until a model provider may serve again when ``exc`` (or a cause) is a call it refused before any request left
    (``LLMUnavailableError`` with ``sent=False``: the circuit is open, or the call was not let out); None otherwise.

    Nothing was sent, so the record is not at fault and no attempt of it was used: it waits for the provider instead of failing.
    A failure after a request went out (``sent=True``) stays an ordinary counted one: the document may have caused it."""
    from app.utils.llm import LLMUnavailableError

    # The operation's own error and what it was raised from (``__cause__``), never ``__context__``: an error raised while a refusal was
    # being handled is not the refusal.
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        nxt = cause.__cause__
        if isinstance(cause, LLMUnavailableError) and cause.sent is False and getattr(cause, "rate_limited", False) is not True:
            wait = cause.retry_after
            return max(0.0, float(wait)) if isinstance(wait, (int, float)) and math.isfinite(float(wait)) else 0.0
        cause = nxt
    return None


def plan_deferral(
    record: Mapping[str, object],
    retry_after_seconds: float,
    *,
    now_ms: int,
    max_total_seconds: float,
    new_run: bool = False,
) -> DeferralPlan:
    """When to send the record again, and whether waiting has gone on too long.

    The run of waits carries on from the record's last deferral unless that
    one ended more than the whole allowance ago, which means the record was
    left alone long enough to count as a new wait. ``new_run`` starts a new
    run now regardless, for a record found to be waiting behind its own
    connector's backlog; it still gives up if this one wait is too long.
    """
    max_total_ms = max_total_seconds * 1000
    not_before = now_ms + max(_MIN_WAIT_MS, math.ceil(retry_after_seconds * 1000))
    since = _number(record.get(RATE_LIMITED_SINCE_FIELD))
    previous_not_before = _number(record.get(RETRY_NOT_BEFORE_FIELD))
    if (
        new_run
        or since is None
        or previous_not_before is None
        or now_ms - previous_not_before > max_total_ms
    ):
        since = now_ms
    since_ms = int(min(since, now_ms))
    return DeferralPlan(
        not_before_ms=not_before,
        since_ms=since_ms,
        give_up=not_before - since_ms > max_total_ms,
    )


def deferral_updates(plan: DeferralPlan, *, reason: str, record: Mapping[str, object], now_ms: int) -> dict:
    """The record's fields while it waits: QUEUED, with nothing claiming it."""
    updates: dict[str, object] = {
        "indexingStatus": ProgressStatus.QUEUED.value,
        "queuedAtTimestamp": now_ms,
        "processingStartedAt": None,
        "reason": reason,
        RETRY_NOT_BEFORE_FIELD: plan.not_before_ms,
        RATE_LIMITED_SINCE_FIELD: plan.since_ms,
        # Set with the wait and cleared when the wait is over (cleared_deferral, or the sweep's claim that re-sends the record): the sweep seeks the
        # records that carry it, so a record whose wait was acted on is not read again.
        DEFERRAL_PENDING_FIELD: True,
    }
    if record.get("parsingStatus") == ProgressStatus.IN_PROGRESS.value:
        updates["parsingStatus"] = ProgressStatus.NOT_STARTED.value
    # A deferral continues the run the record is in; a record from before the run fields existed gains its start.
    updates.update(run_reference(record, WriteKind.QUEUE, now_ms))
    return updates


# After a hold ends (``services/messaging/work_hold.py``) its records are sent again within this and one recovery pass.
HOLD_RECHECK_MS = 60_000


def set_aside_updates(record: Mapping[str, object], *, now_ms: int) -> dict:
    """The fields of a record whose event is taken off the queue while its organisation or connector is on hold. The
    sweep, which passes over what is on hold, sends it again afterwards. ``rateLimitedSince`` stays empty: the time on
    hold must not count as a source refusing the record."""
    plan = DeferralPlan(not_before_ms=now_ms + HOLD_RECHECK_MS, since_ms=now_ms, give_up=False)
    return {**deferral_updates(plan, reason="", record=record, now_ms=now_ms), "reason": None, RATE_LIMITED_SINCE_FIELD: None}


def is_deferred(record: Mapping[str, object]) -> bool:
    return record.get(RETRY_NOT_BEFORE_FIELD) is not None or record.get(RATE_LIMITED_SINCE_FIELD) is not None


def cleared_deferral() -> dict[str, None]:
    return {RETRY_NOT_BEFORE_FIELD: None, RATE_LIMITED_SINCE_FIELD: None, DEFERRAL_PENDING_FIELD: None}


def deferral_due(record: Mapping[str, object], now_ms: float) -> bool | None:
    """For the sweep: None if the record is not waiting on a rate limit, else
    whether its wait is over.

    A wait counts only while it is the latest thing to have queued the record
    and the sweep has not already re-sent it: a queue time or a re-send at or
    after ``retryNotBefore`` means something has acted on the record since.
    """
    not_before = _number(record.get(RETRY_NOT_BEFORE_FIELD))
    if not_before is None:
        return None
    for later in (record.get("queuedAtTimestamp"), record.get("lastRepublishedAt")):
        stamp = _number(later)
        if stamp is not None and stamp >= not_before:
            return None
    return now_ms >= not_before
