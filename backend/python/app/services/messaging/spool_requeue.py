"""The hand-back for a record whose spool had no room (``app/utils/spool.py``)."""

from __future__ import annotations

from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt


class SpoolFullRequeue(RequeueWithoutAttempt):
    """The record spool has no room right now (its budget is spent or its volume is full): the record waits.

    Not counted toward the delivery backstop: the room comes back when the records ahead of it finish, and giving
    up on a record only because the disk was busy would lose it. A record that could never fit is not this (it
    falls back to memory, or fails); one record's wait does not stop the consumer.
    """

    counts_toward_backstop = False
    pauses_consumer = False
