"""What a Gmail sync does with a Drive file a mail links to when Google did not describe the file.

files.get for the file failed, and the failure is neither a refusal (the mailbox owner cannot open the file) nor a
missing Drive scope: those skip the file before this is asked. What is left is a failure that passes (a 5xx, a 429,
a rate limit, the network) or one that says nothing about the file (a domainPolicy 403, a 403 with no reason).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.sources.google.common.gmail_errors import GmailFailure, classify
from app.connectors.sources.google.drive.utils.folder_filter_utils import (
    http_error_summary,
)
from app.services.graph_db.common.record_visibility import in_connector_trash

if TYPE_CHECKING:
    from logging import Logger

#: The name a Drive link's record gets when Google never described the file.
PLACEHOLDER_NAME = "unnamed_attachment"

_PASSING = frozenset({GmailFailure.RATE_LIMITED, GmailFailure.TRANSIENT})


def lookup_passed_failure(error: BaseException) -> bool:
    """Whether Google did not answer just now, so a later read can describe the file."""
    return classify(error) in _PASSING


def keep_placeholder(
    logger: Logger,
    drive_file_id: str,
    message_id: str,
    error: BaseException,
    stored: Any | None,  # noqa: ANN401 - the stored record, any record type
    read_again: list[str] | None,
    *,
    scoped_missing: bool | None = None,
) -> bool:
    """Whether to store the link with the placeholder values the mail gives (no name, no size, a generic type).

    Only for a link with no record yet, after a failure that does not pass: a later read would do no better.

    A stored record is never rewritten from such a failure. It holds the file as Google last described it, and
    placeholder values would replace its name, type and size and leave its indexed content under a record that can
    no longer be indexed. After a failure that passes, the link is not stored either: it is added to `read_again`,
    so the caller reads the mail again on the next sync, which stores the record, brings it back from the trash with
    its restored mail, or replaces a placeholder an earlier sync left. `scoped_missing` says no record exists under
    the link's own id when `stored` is a record kept under an older id: that record is kept, and the mail is still
    read again so it moves to the link's id.
    """
    passed = lookup_passed_failure(error)
    is_placeholder = stored is not None and getattr(stored, "record_name", None) == PLACEHOLDER_NAME
    if scoped_missing is None:
        scoped_missing = stored is None
    if passed and read_again is not None and (scoped_missing or is_placeholder or in_connector_trash(stored)):
        read_again.append(drive_file_id)
    summary = http_error_summary(error)
    if stored is not None:
        logger.warning(f"Google did not describe the Drive file {drive_file_id} linked from message {message_id} "
                       f"({summary}); its stored record is kept as it is.")
        return False
    if passed:
        logger.warning(f"Google did not describe the Drive file {drive_file_id} linked from message {message_id} "
                       f"({summary}); it is stored when a later sync reads the message again.")
        return False
    logger.warning(f"Google did not describe the Drive file {drive_file_id} linked from message {message_id} "
                   f"({summary}); it is stored with the name and type the message gives.")
    return True
