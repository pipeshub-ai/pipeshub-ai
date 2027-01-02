"""Salesforce's own answer to a request that failed.

The stream error helpers turn a failed request into an HTTPException that tells a reader
what to do, and drop what Salesforce said. A sync needs it: a 403 is the org's API limit
when its error code is REQUEST_LIMIT_EXCEEDED, and a missing permission otherwise. So the
connector raises that HTTPException from a ``SalesforceRequestFailed`` that keeps
Salesforce's status and error code, and ``salesforce_error`` finds it again.

A request without an answer is told in the same form, with a code of the connector's own
(``RequestUnanswered``): the generated data source keeps only an exception's text.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Optional

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.error.stream_errors import (
    map_source_status,
    mark_connector_paused,
)

if TYPE_CHECKING:
    from fastapi import HTTPException

_MAX_DETAIL = 300
_UNKNOWN_OBJECT = re.compile(r"sObject type '(\w+)' is not supported")
# What Salesforce says of a query comes after the part of the query it points at.
_QUOTED_QUERY = re.compile(r"\A.*ERROR at Row:\d+:Column:\d+\s*", re.DOTALL)

LIMIT_EXCEEDED = "REQUEST_LIMIT_EXCEEDED"
QUERY_TIMEOUT = "QUERY_TIMEOUT"  # sent with a 400
# The connected account may not read the object, or a field the query needs.
OBJECT_REFUSED = "INVALID_TYPE"
FIELD_REFUSED = "INVALID_FIELD"
# The connected account, or its whole org, may not use the API.
API_OFF = ("API_DISABLED_FOR_ORG", "API_CURRENTLY_DISABLED")

# The connector's own codes, for a request Salesforce gave no answer to. Their text is written for people.
NO_ANSWER = "NO_ANSWER"
TIMED_OUT = "TIMED_OUT"
SIGN_IN_NOT_RENEWED = "SIGN_IN_NOT_RENEWED"
ACCOUNT_CHANGED = "ACCOUNT_CHANGED"
RIGHT_LOST = "RIGHT_LOST"
ANOTHER_ORG = "ANOTHER_ORG"
# The status each stands for (stream_errors.py).
UNANSWERED = {
    NO_ANSWER: HttpStatusCode.BAD_GATEWAY.value,
    TIMED_OUT: HttpStatusCode.GATEWAY_TIMEOUT.value,
    SIGN_IN_NOT_RENEWED: HttpStatusCode.BAD_GATEWAY.value,
    ACCOUNT_CHANGED: HttpStatusCode.UNAUTHORIZED.value,
    RIGHT_LOST: HttpStatusCode.FORBIDDEN.value,
    ANOTHER_ORG: HttpStatusCode.UNAUTHORIZED.value,
}

# Salesforce sends no Retry-After. Its limits per hour and per day move along with the clock; the other one passes as
# soon as a long request ends.
_ALLOWANCE_WAIT_S = "3600"
_BUSY_WAIT_S = "60"

# What people read on a record. ``record_waits.py`` knows a failed one by these words.
NOT_SEEN = (
    "Salesforce does not show this item to the account PipesHub is signed in with. It was deleted there, or that "
    "account may not read it."
)
KIND_REFUSED = (
    "The Salesforce account PipesHub is signed in with may not read this kind of item, or a field PipesHub needs of it. "
    "Give it Read access there."
)
API_REFUSED = (
    "The account PipesHub is signed in with may not use Salesforce's API now. Give it the API Enabled permission, and check "
    "that your org still has API access."
)
DAY_SPENT = "Your Salesforce org has used up the API requests it may make in 24 hours. Please try again later."
BUSY = "Salesforce is busy with other long requests of your org. Please try again in a minute."


class SalesforceRequestFailed(RuntimeError):
    def __init__(self, status: Optional[int], body: object) -> None:
        self.status = status
        self.error_code, text = _first_error(body)
        self.detail = _QUOTED_QUERY.sub("", text)[:_MAX_DETAIL]
        unknown = _UNKNOWN_OBJECT.search(text)
        # The object of the query Salesforce says it does not have, as it says it to a user who may not read it.
        self.unknown_object = unknown.group(1) if unknown else None
        parts = (f"HTTP {status}" if status else None, self.error_code, self.detail)
        super().__init__(" ".join(part for part in parts if part) or "no answer")

    @property
    def too_many_at_once(self) -> bool:
        """Too many long requests of the org at the same time, which passes once one of them ends. Salesforce
        sends the error code of a spent allowance; only its text tells the two apart."""
        return self.error_code == LIMIT_EXCEEDED and "concurrent" in self.detail.lower()

    @property
    def chatter_hour_spent(self) -> bool:
        """The connected user's Chatter requests of this hour are used up; every other request still works."""
        return self.error_code == LIMIT_EXCEEDED and self.status == 503 and not self.too_many_at_once

    @property
    def day_spent(self) -> bool:
        """The org's API requests of the last 24 hours are used up."""
        return self.error_code == LIMIT_EXCEEDED and not self.chatter_hour_spent and not self.too_many_at_once


class RequestUnanswered(Exception):
    """A request that got no answer, for ``code`` (``UNANSWERED``). Its text has the form of Salesforce's errors."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(json.dumps([{"errorCode": code, "message": message}]))


def _first_error(body: object) -> tuple[Optional[str], str]:
    """REST errors are a list of {"errorCode", "message"}; the OAuth endpoint answers one
    object with "error" and "error_description". Anything else is kept as text."""
    if isinstance(body, bytes):
        body = body.decode(errors="replace")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return None, body
    if isinstance(body, list) and body and isinstance(body[0], dict):
        body = body[0]
    if isinstance(body, dict):
        code = body.get("errorCode") or body.get("error")
        message = body.get("message") or body.get("error_description") or ""
        return (str(code) if code else None), str(message)
    return None, str(body or "")


def salesforce_error(error: Optional[BaseException]) -> Optional[SalesforceRequestFailed]:
    """The Salesforce answer behind ``error``, if any, through its causes."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, SalesforceRequestFailed):
            return error
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return None


def refuses(error: BaseException, sobject: str) -> bool:
    """Whether Salesforce says it has no ``sobject`` for the connected account: a missing right, which no later sync mends.
    A query can also fail on another object it reads; describe answers that there is no such resource."""
    answer = salesforce_error(error)
    return answer is not None and (
        answer.unknown_object == sobject
        or (answer.status == HttpStatusCode.NOT_FOUND.value and answer.error_code == "NOT_FOUND")
    )


def not_told(error: BaseException) -> bool:
    """Whether the connected account may not ask for this object, or for one of these fields. No later sync mends that."""
    answer = salesforce_error(error)
    return answer is not None and answer.error_code in (OBJECT_REFUSED, FIELD_REFUSED)


def stream_error(
    answer: SalesforceRequestFailed, *, connector: str, retry_after: Optional[str] = None,
) -> Optional[HTTPException]:
    """What a reader is told after ``answer``, and what the indexer goes by; None when it says nothing to go by."""
    status, reason = answer.status, None
    if answer.error_code in UNANSWERED:
        status, reason = UNANSWERED[answer.error_code], answer.detail
    elif answer.too_many_at_once:
        status, retry_after, reason = HttpStatusCode.TOO_MANY_REQUESTS.value, _BUSY_WAIT_S, BUSY
    elif answer.error_code == LIMIT_EXCEEDED:
        status, retry_after = HttpStatusCode.TOO_MANY_REQUESTS.value, _ALLOWANCE_WAIT_S
        if answer.day_spent:
            reason = DAY_SPENT
    elif answer.error_code in (OBJECT_REFUSED, FIELD_REFUSED):
        reason = KIND_REFUSED
    elif answer.error_code in API_OFF:
        reason = API_REFUSED
    elif answer.error_code == QUERY_TIMEOUT:
        status = HttpStatusCode.GATEWAY_TIMEOUT.value
    elif status == HttpStatusCode.NOT_FOUND.value:
        reason = NOT_SEEN
    if status is None or status < HttpStatusCode.BAD_REQUEST.value:
        return None
    mapped = map_source_status(status, connector=connector, retry_after=retry_after, reason=reason)
    # The day's allowance is the whole org's, so every record of the connector waits for it.
    return mark_connector_paused(mapped) if answer.day_spent else mapped
