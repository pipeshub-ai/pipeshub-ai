"""What a failed Dropbox call means, read from the error the data source returns.

`DropboxDataSource` turns every SDK exception into ``DropboxResponse(success=False, error=str(exc))``, so the kind of
failure is only in that text. One job: tell apart the failures the connector must handle differently.

  - auth: the token or the refresh token was refused (AuthError: invalid_access_token, expired_access_token after a
    failed refresh, missing_scope, user_suspended ...). The SDK reports a revoked refresh token as
    invalid_access_token (dropbox_client.py, the 400 invalid_grant branch).
  - reset: a listing or event cursor that Dropbox invalidated (ListFolderContinueError.reset,
    GetTeamEventsContinueError.reset / bad_cursor, and the invalid_cursor of the sharing and team lists).
  - not found: LookupError.not_found and SharedFolderAccessError.invalid_id: the item is gone, or this member
    cannot see it.
"""

from __future__ import annotations

import logging

from app.utils import error_class

_AUTH_MARKERS = ("AuthError", "invalid_access_token", "expired_access_token", "invalid_grant", "missing_scope")
_RESET_MARKERS = ("'reset'", "ListFolderContinueError('reset'", "bad_cursor", "invalid_cursor", "reset/")


def is_auth_error(error: object) -> bool:
    text = str(error or "")
    return any(marker in text for marker in _AUTH_MARKERS)


def is_member_suspended(error: object) -> bool:
    return "user_suspended" in str(error or "")


def is_cursor_reset(error: object) -> bool:
    text = str(error or "")
    return any(marker in text for marker in _RESET_MARKERS)


def missing_scope(error: object) -> str | None:
    """The scope Dropbox says the token lacks, when that is the error."""
    text = str(error or "")
    marker = "required_scope='"
    if "missing_scope" not in text or marker not in text:
        return None
    return text.split(marker, 1)[1].split("'", 1)[0]


def error_kind(error: object) -> str:
    """What a failed Dropbox call says, without its text, which can quote a member's email (docs/logging.md, "Personal
    data"): one word from a fixed set, for a log line, a skipped part of a sync or an exception's message."""
    if isinstance(error, BaseException):
        return type(error).__name__
    if error is None or error == "":
        return "unknown"
    if is_member_suspended(error):
        return "user_suspended"
    if missing_scope(error):
        return "missing_scope"
    if is_auth_error(error):
        return "auth_error"
    if is_cursor_reset(error):
        return "cursor_reset"
    text = str(error)
    if "RateLimitError" in text or "too_many_" in text:
        return "rate_limited"
    # Tags, never class names: SharedFolderAccessError('invalid_id') is a missing folder, not a refusal.
    if "not_found" in text or "invalid_id" in text or "invalid_file" in text:
        return "not_found"
    if "access_denied" in text or "no_permission" in text:
        return "access_denied"
    return "dropbox_error"


def log_unexpected(logger: logging.Logger, what: str, exc: BaseException, *, level: int = logging.ERROR) -> None:
    """``what`` failed unexpectedly: logged with the error's type and its stack frames, never its text, which can quote a
    member's email. ``what`` carries no email either."""
    error_class.log_failure(
        logger, "dropbox.step.failed", exc, level=level, include_error_text=False, step=what, stacklevel=2,
    )
