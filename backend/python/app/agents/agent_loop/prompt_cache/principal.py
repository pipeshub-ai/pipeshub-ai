"""Who a provider prompt cache belongs to: the authenticated caller of the request.

A cache holds what one caller was shown, so its key is scoped to that caller and
never to the identity the agent runs as (its creator, or a bound service
account), which many callers share.
"""

from __future__ import annotations

import uuid
from typing import Any


def cache_principal(user_context: dict[str, Any], caller_email: str | None = None) -> str:
    """The principal for the request's authenticated identity.

    - a signed-in person: their user id;
    - a service caller that names the person it speaks for (the Slack bot's
      ``callerEmail``): that person;
    - any other service caller: that service account;
    - nothing identified: a fresh value, so the run shares no cache with anyone.
    """
    user_id = str((user_context or {}).get("userId") or "").strip()
    if (user_context or {}).get("isServiceAccount"):
        email = (caller_email or "").strip().casefold()
        if email:
            return f"caller:{email}"
        return f"sa:{user_id}" if user_id else f"anon:{uuid.uuid4().hex}"
    return f"user:{user_id}" if user_id else f"anon:{uuid.uuid4().hex}"
