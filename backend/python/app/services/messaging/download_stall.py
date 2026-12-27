"""The hand-back for a record whose source stopped sending its file (``ApiCallTimedOut`` in ``app/utils/api_call.py``)."""

from __future__ import annotations

from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt

# How long a record whose download stalled waits before it is tried again: long enough for a slow source to recover.
DOWNLOAD_STALL_REQUEUE_DELAY_S = 120.0


class DownloadStalledRequeue(RequeueWithoutAttempt):
    """The file's download stalled (no connection, or no bytes for the read limit): the record tries again after a wait.

    Not counted as an attempt, so a slow source cannot use up a healthy file's attempts. It counts toward the delivery
    backstop, so a source that never answers still ends the record. One record's wait does not stop the consumer.
    """

    pauses_consumer = False
    give_up_label = "The file's source stopped sending it"
    give_up_user_reason = "The source of this file stopped responding while it was downloaded, so PipesHub stopped trying. Reindex it later."

    def __init__(self, message: str) -> None:
        super().__init__(message, delay_s=DOWNLOAD_STALL_REQUEUE_DELAY_S)
