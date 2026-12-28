"""A client whose saved settings can never build it."""

from __future__ import annotations

from typing import Final

TOOLSET_SETTINGS_PLACE: Final = "Workspace → Actions"
# Who can fix a missing setting, as the person reads it.
ADMIN_FIX_SITE_URL: Final = f"an admin must add the site URL in {TOOLSET_SETTINGS_PLACE}"
ADMIN_FIX_AUTH_TYPE: Final = f"an admin must choose a supported sign-in method in {TOOLSET_SETTINGS_PLACE}"
USER_FIX_CREDENTIALS: Final = f"connect it again in {TOOLSET_SETTINGS_PLACE} and fill in every sign-in field"


class ClientConfigError(ValueError):
    """The client's saved settings can never build it: a setting is missing or one the client does not support.

    Retrying the build cannot help, so a caller that would wait for the client (a run's capability re-check) fails
    at once instead. Raise it only when the settings were read and are wrong, never when they could not be read: an
    outage is not an absence. ``fix`` is code-written words for the person (who must do what, and where); it never
    holds exception text, settings values or secrets. ``str(error)`` stays the message for logs and for the agent.
    """

    log_error_class = "misconfigured"

    def __init__(self, message: str, *, fix: str | None = None) -> None:
        super().__init__(message)
        self.fix = fix


__all__ = [
    "ADMIN_FIX_AUTH_TYPE",
    "ADMIN_FIX_SITE_URL",
    "TOOLSET_SETTINGS_PLACE",
    "USER_FIX_CREDENTIALS",
    "ClientConfigError",
]
