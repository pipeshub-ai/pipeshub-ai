from http import HTTPStatus
from typing import Any, Dict, List, Optional

from googleapiclient.errors import HttpError

# Google's reasons for a 403 caused by the token lacking a scope, as opposed to the user
# lacking access to the item.
_MISSING_SCOPE_REASONS = frozenset({"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"})
# Reasons for a 403 that is a quota or rate limit: the call may succeed later.
_QUOTA_REASONS = frozenset({
    "rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "quotaExceeded", "RATE_LIMIT_EXCEEDED",
})


def is_missing_scope_error(error: BaseException) -> bool:
    """Whether Google refused a call because the token was not granted the scope it needs."""
    if not isinstance(error, HttpError) or error.resp.status != HTTPStatus.FORBIDDEN:
        return False
    details = getattr(error, "error_details", None)
    if not isinstance(details, list):
        return False
    return any(isinstance(d, dict) and d.get("reason") in _MISSING_SCOPE_REASONS for d in details)


def is_unreadable_file_error(error: BaseException) -> bool:
    """Whether Drive refused a file because this user cannot open it (no access, or no such file), as opposed
    to a missing scope, a quota or a server problem, which say nothing about the file."""
    if not isinstance(error, HttpError):
        return False
    status = error.resp.status
    if status == HTTPStatus.NOT_FOUND:
        return True
    if status != HTTPStatus.FORBIDDEN or is_missing_scope_error(error):
        return False
    details = getattr(error, "error_details", None)
    reasons = {d.get("reason") for d in details if isinstance(d, dict)} if isinstance(details, list) else set()
    return not reasons & _QUOTA_REASONS


class GoogleConnectorError(Exception):
    """Base exception for Google connector errors"""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        self.message = message
        self.details = details or {}
        super().__init__(self.message)


class GoogleAuthError(GoogleConnectorError):
    """Raised when there's an authentication error with Google services"""

    pass


class GoogleDriveError(GoogleConnectorError):
    """Base exception for Google Drive specific errors"""

    pass


class GoogleMailError(GoogleConnectorError):
    """Base exception for Gmail specific errors"""

    pass


class DriveSyncIncomplete(GoogleDriveError):
    """A Drive run that could not read part of Drive. Raised at its end, after everything else it could do,
    so the run is recorded as failed and read again next time."""

    pass


class DriveOperationError(GoogleDriveError):
    """Raised when a Drive operation fails"""

    pass


class DrivePermissionError(GoogleDriveError):
    """Raised when there's a permission issue with Drive operations"""

    pass


class DriveSyncError(GoogleDriveError):
    """Raised when Drive sync operations fail"""

    pass


class MailOperationError(GoogleMailError):
    """Raised when a Gmail operation fails"""

    pass


class MailSyncError(GoogleMailError):
    """Raised when Gmail sync operations fail"""

    pass


class MailThreadError(GoogleMailError):
    """Raised when Gmail thread operations fail"""

    pass


class AdminOperationError(GoogleConnectorError):
    """Raised when Google Admin operations fail"""

    pass


class UserOperationError(GoogleConnectorError):
    """Raised when user-related operations fail"""

    pass


class BatchOperationError(GoogleConnectorError):
    """Raised when batch operations fail"""

    def __init__(
        self,
        message: str,
        failed_items: List[Dict[str, Any]],
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message, details)
        self.failed_items = failed_items


class AdminServiceError(GoogleConnectorError):
    """Base exception for admin service errors"""

    pass


class AdminAuthError(AdminServiceError):
    """Raised when there's an authentication error with admin services"""

    pass


class AdminListError(AdminServiceError):
    """Raised when listing resources (users, groups, domains) fails"""

    pass


class AdminDelegationError(AdminServiceError):
    """Raised when domain-wide delegation fails"""

    pass


class ServiceAccountKeyError(AdminAuthError, AdminDelegationError):
    """The saved service account key cannot be loaded: not JSON, or not a usable key.

    Both bases are kept because these failures were raised as one or the other before.
    """

    pass


class AdminQuotaError(AdminServiceError):
    """Raised when hitting API quotas"""

    pass
