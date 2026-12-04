"""The authentication middleware's two steps a route test needs for an explicit replace or delete of an unreadable
value: bind the verified token's org context, then bind the grant (``app.api.middlewares.auth.authMiddleware``)."""

from __future__ import annotations

from typing import Any

from app.api.middlewares.token_policy import AuthTokenType
from app.config.replace_unreadable import bind_grant
from app.core.org_context import OrgContext, bind


async def authenticate_for_grant(request: Any, user: dict[str, Any]) -> None:  # noqa: ANN401
    """``bind_grant`` under the org context the middleware would bind for ``user``; none when the token has no org."""
    org_id = user.get("orgId")
    if not org_id:
        await bind_grant(request, user)
        return
    scoped = user.get("token_type") == AuthTokenType.SCOPED.value
    ctx = OrgContext(org_id, user.get("userId"), "service" if scoped else "user", "scoped_jwt" if scoped else "jwt", "req-test")
    with bind(ctx):
        await bind_grant(request, user)
