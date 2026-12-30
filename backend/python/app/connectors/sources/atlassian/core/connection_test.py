"""What a failed Jira connection test means for the person who set the connector up."""

from http import HTTPStatus

from app.connectors.core.base.connector.connector_service import ReaderWrittenInitError
from app.utils.api_call import ApiCallError


def jira_connection_error(status: int | None, site: str | None, check: str) -> ReaderWrittenInitError:
    """The error for an answer other than 200 to "who am I". ``check`` says what to look at when Jira refuses the sign-in.

    Its cause carries the status, so an outage is answered as one and never as wrong credentials.
    """
    at = f"Jira at {site}" if site else "Jira"
    if status == HTTPStatus.UNAUTHORIZED:
        message = f"{at} rejected the credentials (HTTP 401). {check}"
    elif status == HTTPStatus.FORBIDDEN:
        message = f"{at} accepted the sign-in but refused access (HTTP 403). Give the connector's account access to Jira."
    elif status == HTTPStatus.NOT_FOUND:
        message = f"No Jira was found at {site or 'the configured address'} (HTTP 404). Check the site URL in the connector's settings."
    elif status == HTTPStatus.TOO_MANY_REQUESTS:
        message = f"{at} is limiting this account's requests right now (HTTP 429). Try again in a few minutes."
    else:
        message = f"{at} did not answer the connection test (HTTP {status or 'no response'}). Try again in a few minutes."
    error = ReaderWrittenInitError(message)
    error.__cause__ = ApiCallError(message, status_code=status)
    return error
