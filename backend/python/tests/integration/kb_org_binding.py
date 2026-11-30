"""Run a service the way a request reaches it: with the caller's organisation bound.

The collection role reads take the organisation of the request context and never the user's own record, so a call made outside a
request or a job (the tests that drive ``KnowledgeBaseService`` directly) finds no role. The app binds the organisation per request
(``ensure_org_context``) and the storage-release job runs under ``for_org``; this wrapper does the same for a test's service.
"""
from __future__ import annotations

from typing import Any

from app.core.org_context import for_org


class InOrg:
    """Every call to a coroutine method of ``service`` runs with ``org_id`` bound; other attributes pass through."""

    def __init__(self, service: Any, org_id: str) -> None:  # noqa: ANN401
        self._service, self._org_id = service, org_id

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        attr = getattr(self._service, name)
        if not callable(attr):
            return attr

        async def call(*args: object, **kwargs: object) -> object:
            with for_org(self._org_id, job="kb-it"):
                return await attr(*args, **kwargs)

        return call
