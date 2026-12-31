"""What to say when a create was sent and Jira's answer never came. Shared by Jira Cloud and Jira Data Center."""

import httpx

CREATE_UNCONFIRMED = (
    "Jira did not confirm in time, so the issue may already have been created. "
    "Look for it in Jira before trying again."
)


def create_unconfirmed(error: Exception) -> bool:
    """Whether the create may have reached Jira: it was sent, and only the answer is missing."""
    return isinstance(error, (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError))
