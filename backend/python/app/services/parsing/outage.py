"""Which failures of a parse say the parsing service is unavailable, and nothing about the record.

An attempt measures whether the record can be processed. A parse the service refused before it did any work for the
record (its circuit is open, the connection was never made, it answered 429, or a 424 ``PARSE_BACKPRESSURE`` that
sent nothing) is the service being unavailable: the record waits for it and no attempt is used. A request that reached the
service and failed there (a reset connection, a 5xx, a parse that killed the pod) may be the record's doing, so it stays
a counted failure.

This is the one place that decides it (``dependency_outage``); the record handler hands the record back for
the wait it returns.
"""

from __future__ import annotations

import math
from typing import NamedTuple

from app.services.base_client import (
    ServiceBackpressureError,
    ServiceUnavailableError,
)
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.parsing.client import ParsingClientError
from app.services.parsing.interface import (
    AI_SETTINGS_UNAVAILABLE_REASON,
    ParseErrorCode,
)
from app.utils.user_errors import WAITING_FOR_AI_SETTINGS, WAITING_FOR_PARSING_CAPACITY

PARSING_SERVICE_NAME = "ParsingService"


class Outage(NamedTuple):
    """``wait_s``: seconds the service asked to wait (0.0 when it named none). ``reason``: what the record shows it waits for."""

    wait_s: float
    reason: str
    dependency: str


def _wait_of(retry_after: object) -> float:
    if isinstance(retry_after, bool) or not isinstance(retry_after, (int, float)) or not math.isfinite(retry_after):
        return 0.0
    return max(0.0, float(retry_after))


def _outage_of(error: BaseException) -> Outage | None:
    from app.services.docling.client import DoclingNotServing

    if isinstance(error, DoclingNotServing):
        # Docling never received the file: the same signal, the same wait, the same bound as the parsing service's.
        return Outage(error.delay_s or 0.0, WAITING_FOR_PARSING_CAPACITY, "docling")
    if isinstance(error, ServiceUnavailableError):
        # A drain has its own hand-back (``ParseDrained``); any attempt that may have reached the service is counted.
        if error.delivered is False and error.drained is not True and error.service_name == PARSING_SERVICE_NAME:
            return Outage(0.0, WAITING_FOR_PARSING_CAPACITY, "parsing_service")
        return None
    if isinstance(error, ServiceBackpressureError):
        if error.delivered is False and error.service_name == PARSING_SERVICE_NAME:
            return Outage(_wait_of(error.retry_after), WAITING_FOR_PARSING_CAPACITY, "parsing_service")
        return None
    if isinstance(error, ParsingClientError) and error.code == ParseErrorCode.PARSE_BACKPRESSURE and error.waits_for_service is True:
        reason = (
            WAITING_FOR_AI_SETTINGS
            if error.details.get("reason") == AI_SETTINGS_UNAVAILABLE_REASON
            else WAITING_FOR_PARSING_CAPACITY
        )
        return Outage(_wait_of(error.details.get("retry_after")), reason, "parsing_service")
    return None


def dependency_outage(exc: BaseException) -> Outage | None:
    """The outage ``exc`` (or an error it was raised from) reports: a refusal that used no attempt of the record; None when the
    failure is not that and is counted as before.

    Reads ``__cause__`` only, never ``__context__``: an error raised while a refusal was being handled is not the refusal.
    A failure that is already a hand-back with its own wait (a drain, a capacity wait) is not this one; Docling not serving is.
    """
    seen: set[int] = set()
    error: BaseException | None = exc
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        outage = _outage_of(error)
        if outage is not None:
            return outage
        if isinstance(error, RequeueWithoutAttempt):
            return None
        error = error.__cause__
    return None
