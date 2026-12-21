"""Tells whether the app lacks the Microsoft Graph application permission Sites.FullControl.All, and when a run
must read every item's permissions again because of it.

Without it, Graph's delta never reports a change to who can open an item that has its own permissions (a user
added to or removed from it). Graph documents this ("to process permissions correctly your application will need
to request Sites.FullControl.All"), and a live tenant behaved so. The permission is not required: a read-only app
keeps access correct by a full read of every library's permissions once per interval (permission_rescan_due).

Listing a site's permissions (GET /sites/{id}/permissions) needs exactly that permission, and every tenant has
a root site, so the answer depends on nothing but the grant. It counts as missing only when the root site
itself can be read and its permissions answer 403: any other answer (throttling, a server error, a site that
cannot be read) proves nothing, and the check says it cannot tell.
"""

from __future__ import annotations

import math
import os
from http import HTTPStatus
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiolimiter import AsyncLimiter
    from msgraph import GraphServiceClient

GRAPH_PERMISSION = "Sites.FullControl.All"
PERMISSION_RESCAN_HOURS_ENV = "SHAREPOINT_PERMISSION_RESCAN_HOURS"
DEFAULT_PERMISSION_RESCAN_HOURS = 1.0
_MS_PER_HOUR = 3_600_000


def permission_rescan_hours() -> float:
    """Hours between full permission reads; a value that is not a finite number of hours or more is the default."""
    try:
        hours = float(os.getenv(PERMISSION_RESCAN_HOURS_ENV, ""))
    except ValueError:
        return DEFAULT_PERMISSION_RESCAN_HOURS
    return hours if math.isfinite(hours) and hours >= 0 else DEFAULT_PERMISSION_RESCAN_HOURS


def permission_rescan_interval_text() -> str:
    """The interval as an admin reads it: "hour", "6 hours", "30 minutes", "sync" for 0."""
    hours = permission_rescan_hours()
    if hours == 0:
        return "sync"
    if hours < 1:
        return f"{hours * 60:g} minutes"
    return "hour" if hours == 1 else f"{hours:g} hours"


def permission_rescan_due(*, graph_missing: bool | None, last_rescan_at_ms: int | None, now_ms: int) -> bool:
    """Whether this run must read every item's permissions, as delta may have left a change to them out.

    Only a granted permission (False) lets delta be trusted; one that is missing or could not be told (None) is
    read in full once the interval since the last complete full read has passed, or when there never was one.
    """
    if graph_missing is False:
        return False
    if last_rescan_at_ms is None:
        return True
    return now_ms - last_rescan_at_ms >= permission_rescan_hours() * _MS_PER_HOUR


async def graph_sites_fullcontrol_missing(client: "GraphServiceClient", rate_limiter: "AsyncLimiter") -> bool | None:
    """True when the permission is missing, False when it is granted, None when the answer was not definite."""
    try:
        async with rate_limiter:
            await client.sites.by_site_id("root").get()
    except Exception:
        # The root site must be readable for the next answer to mean anything.
        return None
    try:
        async with rate_limiter:
            await client.sites.by_site_id("root").permissions.get()
    except Exception as e:
        return True if getattr(e, "response_status_code", None) == HTTPStatus.FORBIDDEN else None
    return False
