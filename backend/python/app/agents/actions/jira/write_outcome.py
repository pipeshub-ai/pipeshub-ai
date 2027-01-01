"""What to say when a write to Jira failed, or was only partly made. Shared by Jira Cloud and Jira Data Center."""

import json

import httpx

from app.sources.client.http.http_response import HTTPResponse
from app.sources.client.http.send_ambiguity import (
    classify_httpx_failure,
    is_server_error,
)

CREATE_UNCONFIRMED = (
    "Jira did not confirm it, so the issue may already have been created. "
    "Look for it in Jira before trying again."
)
UPDATE_UNCONFIRMED = (
    "Jira did not confirm it, so some or all of the changes may already have been made. "
    "Check each one on the issue in Jira before trying again."
)
TRANSITION_UNCONFIRMED = "Jira did not confirm it, so it may already have been made; check the issue's status"


def write_unconfirmed(error: Exception) -> bool:
    """Whether the write may have reached Jira: it was sent, and only the answer is missing."""
    return classify_httpx_failure("POST", error) == "maybe_sent"


def failure_text(doing: str, error: Exception) -> str:
    """The error's text, or a plain sentence for a connection failure, whose own text is often empty."""
    if isinstance(error, httpx.TransportError):
        return f"Jira could not be reached while {doing}. Try again in a moment."
    return str(error)


def unfinished_update(error: Exception, *, write_sent: bool, type_changed: bool) -> str | None:
    """What an update cut off by ``error`` may have changed, or None when nothing was."""
    unconfirmed = write_sent and write_unconfirmed(error)
    if type_changed and isinstance(error, httpx.TransportError):
        return "The issue type was changed. " + (
            "Jira did not confirm the other changes, so check the issue before trying them again."
            if unconfirmed else "Jira could not be reached for the other changes. Try those again in a moment."
        )
    return UPDATE_UNCONFIRMED if unconfirmed else None


def refused_write(
    answer: tuple[bool, str], response: HTTPResponse, unconfirmed: str, *, type_changed: bool = False,
) -> tuple[bool, str]:
    """``answer`` to a write Jira refused, corrected for a server error (it may have been made) and for a type
    change that was made before it."""
    body = json.loads(answer[1])
    if is_server_error(response.status):
        body["error"] = unconfirmed
        body.pop("guidance", None)
    if type_changed:
        body["error"] = f"The issue type was changed, but the update did not finish. {body['error']}"
    return answer[0], json.dumps(body)


def refused_transition(response: HTTPResponse) -> str:
    """Why Jira did not change the status, from whichever part of its answer says so."""
    if is_server_error(response.status):
        return TRANSITION_UNCONFIRMED
    try:
        body = response.json()
        reasons = [*(body.get("errorMessages") or []), *(body.get("errors") or {}).values()]
    except (ValueError, TypeError, AttributeError):
        reasons = []
    return "; ".join(map(str, reasons)) or f"Jira refused the status change (status {response.status})"
