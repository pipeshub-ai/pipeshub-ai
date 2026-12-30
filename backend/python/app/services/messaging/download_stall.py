"""How long a record's download waits for its source, and the hand-back when the source stops (``ApiCallTimedOut`` in
``app/utils/api_call.py``)."""

from __future__ import annotations

import asyncio

from app.services.messaging import record_budget
from app.services.messaging.config import messaging_env
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt

# How long a record whose download stalled waits before it is tried again: long enough for a slow source to recover.
DOWNLOAD_STALL_REQUEUE_DELAY_S = 120.0

# The most the connector may take before it starts to answer. Some connectors read a whole page from the source, at the
# pace its rate limit allows, before they send a byte: over 17 minutes has been seen. A shorter wait throws that work
# away and starts it again.
DOWNLOAD_FIRST_ANSWER_S = 1200.0


def first_answer_wait_s() -> float:
    """The wait for the connector's first answer, from now. At most two thirds of what is left of the record's processing
    budget (an earlier download may have used some): a source that never answers must end as a stall (handed back), not as a
    record that ran out of time (a counted failure)."""
    left = messaging_env.record_processing_timeout
    budget = record_budget.current()
    if budget is not None and (ends_at := budget.when()) is not None:
        left = max(ends_at - asyncio.get_running_loop().time(), 0.0)
    return max(min(DOWNLOAD_FIRST_ANSWER_S, left * 2 / 3), 1.0)  # 0 would mean no limit


class DownloadStalledRequeue(RequeueWithoutAttempt):
    """The file's download stalled (no connection, no answer in time, or a body that stopped): the record tries again
    after a wait.

    Not counted as an attempt, so a slow source cannot use up a healthy file's attempts. It counts toward the delivery
    backstop, so a source that never answers still ends the record. One record's wait does not stop the consumer.
    """

    pauses_consumer = False
    give_up_label = "The file's source stopped sending it"
    give_up_user_reason = "The source of this file stopped responding while it was downloaded, so PipesHub stopped trying. Reindex it later."

    def __init__(self, message: str) -> None:
        super().__init__(message, delay_s=DOWNLOAD_STALL_REQUEUE_DELAY_S)
