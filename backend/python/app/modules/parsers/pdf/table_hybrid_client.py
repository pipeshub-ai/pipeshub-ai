"""A plain client of the Docling service's ``/table-structure`` endpoint.

It is deliberately not a ``BaseServiceClient``: it makes one attempt per batch, never retries and never loops on a 429,
and it never reports to the resource governor's downstream feedback, the backpressure coordinator or the parse-class
limiter, so an outage or a busy service here cannot shrink the index pools or pause record consumers.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import ValidationError

from app.config.constants.service import TokenScopes
from app.core.org_context import bound_org_id
from app.services.docling.table_structure_schema import DEADLINE_HEADER, TableResponse
from app.utils.jwt import generate_jwt

if TYPE_CHECKING:
    from datetime import timedelta

    from app.config.configuration_service import ConfigurationService

UNSUPPORTED_LATCH_S = 300.0  # an old service (404) is not asked again for this long
DOWN_LATCH_S = 30.0  # after a refused connection no document starts shadow work for this long
CONNECT_TIMEOUT_S = 5.0
# The route refused the bearer: every later request of the document carries the same one, so the document stops sending.
UNAUTHORIZED_STATUSES = (401, 403)


@dataclass
class BatchOutcome:
    """One batch's result. ``kind`` is ``ok`` or the reason every table of the batch carries."""

    kind: str  # ok | service_busy | deadline | invalid_input | unsupported | mode_fast | service_down | unauthorized | timeout | error
    response: TableResponse | None = None
    status_code: int | None = None


async def table_structure_token(
    config_service: ConfigurationService, ttl: timedelta | None = None, *, org_id: str | None = None
) -> str:
    """The bearer ``/table-structure`` admits: the parse service token (``DOCUMENT_PARSE``) for *org_id*, or the bound
    org (the route refuses a token without one). Raises when there is no org or the token cannot be minted; nothing is
    sent without it."""
    org_id = org_id or bound_org_id()
    if not org_id:
        raise LookupError("no org is bound; /table-structure admits only a token for one")
    return await generate_jwt(config_service, {"scopes": [TokenScopes.DOCUMENT_PARSE.value], "orgId": org_id}, ttl)


def request_headers(deadline_ms: int, token: str | None) -> dict[str, str]:
    """The deadline header, and the bearer when there is one. Never logged."""
    headers = {DEADLINE_HEADER: str(max(0, int(deadline_ms)))}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def service_url() -> str:
    return os.getenv("DOCLING_SERVICE_URL", "http://localhost:8081").rstrip("/")


class TableStructureClient:
    def __init__(self, base_url: str | None = None, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._base_url = (base_url or service_url()).rstrip("/")
        self._transport = transport


    async def post_batch(
        self, meta: dict[str, Any], files: dict[str, bytes], *, deadline_ms: int, timeout_s: float, token: str | None = None
    ) -> BatchOutcome:
        """Send one batch with *token* as its bearer (``table_structure_token``). No retry: every failure is an outcome."""
        timeout = httpx.Timeout(timeout_s, connect=min(CONNECT_TIMEOUT_S, timeout_s))
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as http:
                resp = await http.post(
                    f"{self._base_url}/table-structure",
                    data={"meta": json.dumps(meta, separators=(",", ":"))},
                    files={name: (f"{name}.png", data, "image/png") for name, data in files.items()},
                    headers=request_headers(deadline_ms, token),
                )
        except httpx.ConnectError:
            return BatchOutcome("service_down")
        except httpx.TimeoutException:
            return BatchOutcome("timeout")
        except httpx.HTTPError:
            return BatchOutcome("error")
        return outcome_of(resp)


def outcome_of(resp: httpx.Response) -> BatchOutcome:
    """The outcome of one ``/table-structure`` answer, the same for the async and the sync client."""
    code = resp.status_code
    if code == 429:
        return BatchOutcome("deadline" if _error_code(resp) == "deadline" else "service_busy", status_code=code)
    if code == 422:
        return BatchOutcome("invalid_input", status_code=code)
    if code in (404, 405):
        return BatchOutcome("unsupported", status_code=code)
    if code == 409:
        return BatchOutcome("mode_fast" if _error_code(resp) == "mode_not_supported" else "unsupported", status_code=code)
    if code in UNAUTHORIZED_STATUSES:
        return BatchOutcome("unauthorized", status_code=code)
    if code != 200:
        return BatchOutcome("error", status_code=code)
    try:
        return BatchOutcome("ok", TableResponse.model_validate(resp.json()), code)
    except (ValueError, ValidationError):
        return BatchOutcome("error", status_code=code)


def _error_code(resp: httpx.Response) -> str | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    return body.get("errorCode") if isinstance(body, dict) else None
