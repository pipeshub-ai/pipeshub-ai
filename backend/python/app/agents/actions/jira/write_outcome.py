"""What to say when a write to Jira raised instead of answering. Shared by Jira Cloud and Jira Data Center."""

import httpx

from app.sources.client.http.send_ambiguity import classify_httpx_failure

CREATE_UNCONFIRMED = (
    "Jira did not confirm in time, so the issue may already have been created. "
    "Look for it in Jira before trying again."
)
UPDATE_UNCONFIRMED = (
    "Jira did not confirm in time, so the change may already have been made. "
    "Check the issue in Jira before trying again."
)
TRANSITION_UNCONFIRMED = "Jira did not confirm in time, so it may already have been made; check the issue's status"


def write_unconfirmed(error: Exception) -> bool:
    """Whether the write may have reached Jira: it was sent, and only the answer is missing."""
    return classify_httpx_failure("POST", error) == "maybe_sent"


def failure_text(doing: str, error: Exception) -> str:
    """The error's text, or a plain sentence for a connection failure, whose own text is often empty."""
    if isinstance(error, httpx.TransportError):
        return f"Jira could not be reached while {doing}. Try again in a moment."
    return str(error)
