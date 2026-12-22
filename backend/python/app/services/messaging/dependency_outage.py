"""A dependency's outage as a hand-back of the message to the broker."""

from __future__ import annotations

import logging

from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.utils.user_errors import WAITING_FOR_PARSING_CAPACITY

# Hand-backs of one record's wait are logged at WARNING once it has waited this long (shorter outages are routine).
LONG_WAIT_WARNING_S = 900.0
# The message's own copy of when this outage began (ms): it travels with every re-published copy, whatever the broker, and is
# dropped when a counted failure, or any hand-back after a parse returned, is re-published (the dependency answered), so the bound measures one continuous outage.
OUTAGE_SINCE_FIELD = "dependencyOutageSinceMs"
# Which dependency it is (``parsing_service``, ``docling``): a duplicate delivery inside the wait says so in its log line.
OUTAGE_DEPENDENCY_FIELD = "dependencyOutageName"
OUTAGE_FIELDS = (OUTAGE_SINCE_FIELD, OUTAGE_DEPENDENCY_FIELD)


class DependencyUnavailableRequeue(RequeueWithoutAttempt):
    """A service the record needs refused its call before doing any work for it (see ``dependency_outage``): the record
    comes back after the wait, with no attempt counted, so an outage cannot dead-letter it. What bounds it is the time since
    the outage began, carried in the message (``OUTAGE_SINCE_FIELD``)."""

    pauses_consumer = False  # one record's wait; records that do not need the service keep flowing
    counts_toward_backstop = False
    # Neither counts nor clears the broker's delivery count: another hand-back's backstop must survive the alternation.
    keeps_delivery_count = True
    give_up_label = "A service the record needs stayed unavailable"
    # What the record says when a broker's own limit ends the wait (the wall bound has its own message).
    give_up_user_reason = "A service this file needs was not available for a long time, so PipesHub stopped trying. Reindex it later."

    def __init__(
        self, message: str, *, delay_s: float, since_ms: int, dependency: str, reason: str = WAITING_FOR_PARSING_CAPACITY
    ) -> None:
        super().__init__(message, delay_s=delay_s, log_level=logging.INFO)
        self.queued_reason = reason
        self.requeue_payload = {OUTAGE_SINCE_FIELD: since_ms, OUTAGE_DEPENDENCY_FIELD: dependency}
