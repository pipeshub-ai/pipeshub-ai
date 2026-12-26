"""A janitor task's call to a Node internal route, with a service token for one org and one scope."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

import httpx

from app.api.middlewares.caller_role import nodejs_endpoint
from app.config.constants.service import config_node_constants
from app.utils.jwt import mint_service_token
from app.utils.request_context import inject_request_headers

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.config.constants.service import TokenScopes

TIMEOUT_SECONDS = 30.0


class NodeTransport(Protocol):
    async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> tuple[int, Any]: ...


class _Httpx:
    async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> tuple[int, Any]:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.post(url, json=json, headers=inject_request_headers(headers))
        try:
            body = response.json()
        except ValueError:
            body = None
        return response.status_code, body


class NodeCallError(RuntimeError):
    """Node could not be asked, or did not answer 200."""


async def post_to_node(
    config_service: ConfigurationService,
    org_id: str,
    scope: TokenScopes,
    path: str,
    body: dict[str, Any],
    transport: NodeTransport | None = None,
) -> Any:  # noqa: ANN401 - the route's JSON answer
    """Node's JSON answer to ``POST path``; raises :class:`NodeCallError` unless Node answered 200."""
    keys = await config_service.get_config(config_node_constants.SECRET_KEYS.value, use_cache=True)
    secret = keys.get("scopedJwtSecret") if isinstance(keys, dict) else None
    if not isinstance(secret, str) or not secret:
        raise NodeCallError("the service token secret is not available")
    token = mint_service_token(secret, {"orgId": org_id, "scopes": [scope.value]})
    url = f"{await nodejs_endpoint(config_service)}{path}"
    status, answer = await (transport or _Httpx()).post(url, json=body, headers={"Authorization": f"Bearer {token}"})
    if status != 200:
        raise NodeCallError(f"Node answered {status}")
    return answer


__all__ = ["NodeCallError", "NodeTransport", "post_to_node"]
