"""The service token a client signs lives as long as the client says, and a client that says nothing signs it as it always did.

``BaseServiceClient._token_ttl`` is ``None`` for every client but the parsing client, whose parse grant lives as long as the
record's budget. Other callers (and tests) replace ``generate_jwt`` with a function of two arguments, so the TTL is passed
only when there is one.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

from app.config.constants.service import TokenScopes
from app.services.base_client import BaseServiceClient


def _client(ttl: timedelta | None) -> BaseServiceClient:
    client = BaseServiceClient.__new__(BaseServiceClient)
    client.service_name = "extraction"
    client._service_scope = TokenScopes.DOCUMENT_CLASSIFY
    client._config_service = MagicMock()
    client._token_ttl = lambda: ttl  # type: ignore[method-assign]
    return client


async def test_a_client_without_a_ttl_signs_with_the_two_arguments_it_always_did() -> None:
    seen: list[tuple[Any, ...]] = []

    async def two_argument_jwt(config: Any, claims: Any) -> str:  # noqa: ANN401
        seen.append((config, claims))
        return "tok"

    with patch("app.services.base_client.generate_jwt", new=two_argument_jwt):
        headers = await _client(None)._auth_headers("org-1")

    assert headers and len(seen) == 1


async def test_a_client_with_a_ttl_passes_it_to_the_signer() -> None:
    seen: list[timedelta] = []

    async def jwt_with_ttl(_config: Any, _claims: Any, ttl: timedelta) -> str:  # noqa: ANN401
        seen.append(ttl)
        return "tok"

    with patch("app.services.base_client.generate_jwt", new=jwt_with_ttl):
        await _client(timedelta(seconds=90))._auth_headers("org-1")

    assert seen == [timedelta(seconds=90)]
