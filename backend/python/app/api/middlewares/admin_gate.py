"""Route dependency that lets only organisation admins through."""

from fastapi import Request

from app.api.middlewares.auth import AuthRejected
from app.config.constants.http_status_code import HttpStatusCode


async def require_admin_caller(request: Request) -> None:
    # Imported here: app.edition_config pulls in route modules, which import this one.
    from app.edition_config import check_user_is_admin

    user = getattr(request.state, "user", None) or {}
    config_service = request.app.container.config_service()
    if not await check_user_is_admin(user.get("userId", ""), user.get("orgId"), request, config_service):
        raise AuthRejected(HttpStatusCode.FORBIDDEN.value, "Only administrators can do this.", reason="not_admin")


async def require_data_explorer_caller(request: Request) -> None:
    """The data explorer's gate: the edition decides who may use it (``check_data_explorer_access``; here any org admin)."""
    from app.core import org_context
    from app.edition_config import check_data_explorer_access

    ctx = org_context.current()
    config_service = request.app.container.config_service()
    if not await check_data_explorer_access(ctx.user_id or "", ctx.org_id, request, config_service):
        raise AuthRejected(HttpStatusCode.FORBIDDEN.value, "Only administrators can do this.", reason="not_admin")
