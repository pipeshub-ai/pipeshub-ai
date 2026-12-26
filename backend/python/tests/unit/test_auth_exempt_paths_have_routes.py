"""An auth-exempt path of the connectors service must be one a live route serves.

The exempt list lets a request through without a token. A path on it with no route behind
it is dead weight today and an open door the day somebody adds a route there, so each entry
must name a route that exists and is meant to be public.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import connectors_main as cm
from app.api.middlewares import service_auth

_NO_ROUTE_PATHS = [
    "/drive/webhook",
    "/gmail/webhook",
    "/admin/webhook",
    "/webhook",
    "/webhooks/anything",
    "/api/v1/connectors/webhook",
]


def _served(path: str) -> bool:
    """Whether a route registered at exactly this path exists.

    Not a match by a templated route: ``/api/v1/connectors/abc`` is served by
    ``/api/v1/connectors/{connector_id}``, and exempting it would make that authenticated
    route anonymous for that value.
    """
    return any(getattr(route, "path", None) == path for route in cm.app.routes)


# The whole list, so adding or swapping an entry is a reviewed change to this test.
_EXPECTED_EXEMPT = {
    "/health",
    "/health/graph-db",
    "/health/vector-db",
    "/api/v1/connectors/user-access/link/info",
    "/api/v1/connectors/user-access/link/authorize",
    "/api/v1/connectors/user-access/link/complete",
    "/api/v1/connectors/user-access/link/opt-out",
}


class TestEveryExemptPathHasARoute:
    @pytest.mark.parametrize("path", sorted(cm.EXCLUDE_PATHS))
    def test_the_path_is_served_by_a_route(self, path: str) -> None:
        assert _served(path), f"{path} skips authentication but no route serves it"

    def test_a_templated_route_does_not_count_as_serving_a_path(self) -> None:
        templated = [r.path for r in cm.app.routes if "{" in getattr(r, "path", "")]
        assert templated, "the app has templated routes, which is what this guards against"
        concrete = templated[0].split("{")[0] + "abc"
        assert not _served(concrete)

    def test_the_exempt_list_is_exactly_the_reviewed_one(self) -> None:
        assert set(cm.EXCLUDE_PATHS) == _EXPECTED_EXEMPT
        assert len(cm.EXCLUDE_PATHS) == len(_EXPECTED_EXEMPT)

    def test_no_webhook_path_is_exempt(self) -> None:
        assert [p for p in cm.EXCLUDE_PATHS if "webhook" in p.lower()] == []


class TestAWebhookPathNeedsAuth:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", _NO_ROUTE_PATHS)
    async def test_the_middleware_authenticates_it(self, path: str) -> None:
        request = AsyncMock()
        request.url.path = path
        call_next = AsyncMock()
        rejected = HTTPException(status_code=401, detail="Not authenticated")
        with patch.object(service_auth, "authMiddleware", AsyncMock(side_effect=rejected)) as auth:
            response = await cm.authenticate_requests(request, call_next)
        assert response.status_code == 401
        auth.assert_awaited_once()
        call_next.assert_not_awaited()

    @pytest.mark.parametrize("path", _NO_ROUTE_PATHS)
    def test_the_running_app_answers_401_not_404(self, path: str) -> None:
        rejected = HTTPException(status_code=401, detail="Not authenticated")
        with patch.object(service_auth, "authMiddleware", AsyncMock(side_effect=rejected)):
            # Not entered as a context manager: no lifespan, no stores.
            client = TestClient(cm.app, raise_server_exceptions=False)
            assert client.post(path).status_code == 401
