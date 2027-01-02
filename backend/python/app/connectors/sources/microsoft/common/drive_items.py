"""Facts about a driveItem that OneDrive and SharePoint read the same way.

Names and wording come from the driveItem and driveItem delta references
(https://learn.microsoft.com/en-us/graph/api/resources/driveitem,
https://learn.microsoft.com/en-us/graph/api/driveitem-delta).
"""

from __future__ import annotations

from enum import Enum
from http import HTTPStatus
from typing import Any

# Graph answers a delta token it can no longer serve with 410 Gone and a resync error code.
DELTA_RESYNC_STATUS = HTTPStatus.GONE


def is_drive_file(item: Any) -> bool:  # noqa: ANN401
    """True for a file. A ``package`` (a OneNote notebook) is "a package instead of a folder or file" and holds
    children, so it is kept as a container, like a folder."""
    return (
        getattr(item, "root", None) is None
        and getattr(item, "folder", None) is None
        and getattr(item, "package", None) is None
    )


def is_delta_resync(error: Any) -> bool:  # noqa: ANN401
    """True when a drive delta read was refused because its token can no longer be served. The status is the
    documented signal; Graph's message text is not a contract."""
    return getattr(error, "response_status_code", None) == DELTA_RESYNC_STATUS


def enum_text(value: Any) -> str | None:  # noqa: ANN401
    """The wire text of a Graph enum property such as sitePage ``pageLayout`` (``pageLayoutType``), which the SDK
    gives as an Enum and a raw answer as a string."""
    if isinstance(value, Enum):
        return str(value.value)
    return value if isinstance(value, str) else None
