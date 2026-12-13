"""A model provider's rate limit as a hand-back of the message to the broker."""

from __future__ import annotations

from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt


class ProviderRateLimitRequeue(RequeueWithoutAttempt):
    """A model provider asked for a wait longer than a call may spend (its Retry-After): the record comes back after it.

    Not a failure, so no attempt is counted, and the broker holds the message for the provider's wait instead of redelivering
    it after the 15 s retry backoff (which would spend the record's attempts on a provider that said when it is back). It
    does not use the broker's redelivery budget either (Kafka, Redis Streams and PostgreSQL alike). What bounds it is the
    time the record has spent rate-limited, added up by the record handler: past ``RATE_LIMIT_MAX_WAIT_S`` it fails.
    """

    pauses_consumer = False  # one record's wait; other records keep flowing
    counts_toward_backstop = False


class ProviderRefusalRequeue(RequeueWithoutAttempt):
    """A model provider refused a call before any request left (its circuit is open): the record waits for it.

    Used while the record's wait cannot be bounded by its own stored time (``RECORD_DEFERRAL_FIELDS_WRITE`` off), so it counts
    toward the delivery backstop like a Docling outage does; with the fields on the wait is a ``ProviderRateLimitRequeue``,
    bounded by wall time. No attempt is counted either way: nothing was sent, so the record is not at fault.
    """

    pauses_consumer = False  # one record's wait; records that need no model keep flowing
    counts_toward_backstop = True
    give_up_label = "The model provider stayed unavailable"
