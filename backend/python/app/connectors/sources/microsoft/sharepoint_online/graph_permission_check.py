"""Tells whether the app lacks the Microsoft Graph application permission Sites.FullControl.All, and when a run
must read every item's permissions again because of it.

Without it, Graph's delta never reports a change to who can open an item that has its own permissions (a user
added to or removed from it). Graph documents this ("to process permissions correctly your application will need
to request Sites.FullControl.All"), and a live tenant behaved so. The permission is not required: a read-only app
keeps access correct by a full read of every library's permissions once per interval (permission_rescan_due).

The answer is read from the app's own Graph token: its ``roles`` claim lists the application permissions an admin
granted. A grant on chosen sites (Sites.Selected, the root site included) shows there as Sites.Selected,
never as Sites.FullControl.All, so it never switches the re-scan off. A token that cannot be read tells nothing.
"""

from __future__ import annotations

import math
import os
from typing import TYPE_CHECKING

import jwt

if TYPE_CHECKING:
    from azure.core.credentials_async import AsyncTokenCredential

GRAPH_PERMISSION = "Sites.FullControl.All"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
PERMISSION_RESCAN_HOURS_ENV = "SHAREPOINT_PERMISSION_RESCAN_HOURS"
DEFAULT_PERMISSION_RESCAN_HOURS = 1.0
_MS_PER_HOUR = 3_600_000
# Stored access not confirmed within this many re-scan intervals is withdrawn until read again.
FRESHNESS_BOUND_INTERVALS = 2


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


def freshness_bound_text() -> str:
    """The freshness bound as an admin reads it: "2 hours", "90 minutes"."""
    hours = FRESHNESS_BOUND_INTERVALS * permission_rescan_hours()
    return f"{hours * 60:g} minutes" if hours < 1 else f"{hours:g} hours"


def permission_rescan_due(*, graph_missing: bool | None, last_rescan_at_ms: int | None, now_ms: int) -> bool:
    """Whether this run must read every item's permissions, as delta may have left a change to them out.

    Only a granted permission (False) lets delta be trusted; one that is missing or could not be told (None) is
    read in full once the interval since the start of the last run that confirmed every item's permissions has
    passed, or when there never was one. A time in the future proves nothing (a clock running fast, or set back).
    """
    if graph_missing is False:
        return False
    if last_rescan_at_ms is None or last_rescan_at_ms > now_ms:
        return True
    return now_ms - last_rescan_at_ms >= permission_rescan_hours() * _MS_PER_HOUR


def permissions_stale(*, confirmed_at_ms: int | None, now_ms: int) -> bool:
    """Whether the stored access is past its freshness bound: no run that confirmed every item's permissions started
    within FRESHNESS_BOUND_INTERVALS re-scan intervals. Then what a run cannot read loses its access in PipesHub until
    it is read again; inside the bound a throttled or failing read keeps what was stored. Never confirmed is stale, and
    so is a confirmation in the future: written by a clock running fast, or read after the clock was set back."""
    if confirmed_at_ms is None or confirmed_at_ms > now_ms:
        return True
    return now_ms - confirmed_at_ms >= FRESHNESS_BOUND_INTERVALS * permission_rescan_hours() * _MS_PER_HOUR


async def graph_sites_fullcontrol_missing(credential: "AsyncTokenCredential") -> bool | None:
    """True when the app's Graph token does not carry the permission, False when it does, None when the token could
    not be read. The token comes from Microsoft Entra over TLS and may be cached for its lifetime; Microsoft documents
    Graph tokens as opaque to clients, so its signature is not checked here and the claim is only a hint."""
    try:
        # The token the Graph client sends: it asks for a CAE token, which is cached apart from a plain one.
        token = (await credential.get_token(GRAPH_SCOPE, enable_cae=True)).token
        roles = jwt.decode(token, options={"verify_signature": False}).get("roles")
    except Exception:
        return None
    # No roles claim, or one not shaped as a list, grants nothing.
    return not (isinstance(roles, list) and GRAPH_PERMISSION in roles)
