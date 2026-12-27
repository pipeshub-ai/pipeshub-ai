"""What the indexing side does with a parse the parsing service cut by stopping, when it cannot be sent again."""
from __future__ import annotations

import logging

from app.exceptions.indexing_exceptions import IndexingError
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.utils.user_errors import WAITING_FOR_PARSING_CAPACITY

# How long the record waits before it is delivered again: longer when the call's last failure found no parsing pod
# listening, short when a pod answered that it was stopping (another is rolling in).
NO_POD_DELAY_S = 30.0
POD_STOPPING_DELAY_S = 5.0


class ParseDrained(IndexingError, RequeueWithoutAttempt):
    """A parse was cut by the parsing service stopping and could not be sent again in the same call.

    The record is handed back without spending an attempt, up to ``PARSE_DRAIN_REQUEUE_LIMIT`` times per revision.
    ``is_drained`` is True for it, because the original error is its ``__cause__``.
    """

    counts_toward_backstop = True
    pauses_consumer = False  # one record's wait; the rest keep flowing
    give_up_label = "The parsing service kept stopping while this file was parsed"
    queued_reason = WAITING_FOR_PARSING_CAPACITY

    def __init__(self, message: str, *, no_pod_listening: bool = False) -> None:
        super().__init__(message)
        # Set after super(): through the MRO, IndexingError's init runs RequeueWithoutAttempt's, which resets it.
        self.delay_s = NO_POD_DELAY_S if no_pod_listening else POD_STOPPING_DELAY_S
        self.log_level = logging.INFO
