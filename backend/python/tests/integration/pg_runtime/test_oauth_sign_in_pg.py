"""An OAuth sign-in on the PostgreSQL store, run as the connectors role: every key it writes must be one that role may write.

``platform.kv_may`` refuses a write outside a service's prefixes (enforce mode, the default), so a sign-in that keeps anything
elsewhere cannot finish. Every callback handled by ``OAuthProvider`` runs in the connectors service.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base.token_service import oauth_service
from app.connectors.core.base.user_access import sign_in_path
from tests.integration.pg_runtime.test_configuration_service import make


@pytest.fixture(params=["connector", "toolset", "person"])
def credentials_path(request, uid) -> str:
    return {
        "connector": f"/services/connectors/c{uid}/config",
        "toolset": f"/services/toolsets/t{uid}/u{uid}",
        "person": sign_in_path(f"c{uid}", f"u{uid}"),
    }[request.param]


def _provider(service, credentials_path: str) -> oauth_service.OAuthProvider:
    config = oauth_service.OAuthConfig(
        client_id="id", client_secret="secret", redirect_uri="https://app.example/cb",
        authorize_url="https://provider.example/authorize", token_url="https://provider.example/token",
    )
    provider = oauth_service.OAuthProvider(config, service, credentials_path)
    provider.exchange_code_for_token = AsyncMock(return_value=oauth_service.OAuthToken(access_token="access-1"))
    return provider


async def test_a_sign_in_finishes_and_its_code_is_taken_once(monkeypatch, runtime, uid, credentials_path) -> None:
    service = make(monkeypatch, runtime)
    code = f"code-{uid}"
    claim = oauth_service._code_claim_path(credentials_path, code)
    try:
        assert await service.set_config(credentials_path, {"oauth": {"state": "state-1"}})
        provider = _provider(service, credentials_path)

        token = await provider.handle_callback(code, "state-1")

        assert token.access_token == "access-1"
        stored = await service.get_config(credentials_path, use_cache=False)
        assert stored["credentials"]["access_token"] == "access-1"

        # A second callback that read the record before the first one saved is refused by the claim alone.
        assert await service.update_config(credentials_path, lambda _current: {"oauth": {"state": "state-1"}})
        second = _provider(service, credentials_path)
        with pytest.raises(oauth_service.OAuthStateError, match="already submitted"):
            await second.handle_callback(code, "state-1")
        second.exchange_code_for_token.assert_not_awaited()

        db = await runtime.db()
        async with db.runtime_uow() as tx:
            seconds = await tx.fetchval(
                "/* pipeshub:test.claimttl */ SELECT extract(epoch FROM expires_at - now())::int "
                "FROM platform.kv_entries WHERE key = $1",
                claim,
            )
        assert seconds is not None and 0 < seconds <= 600
    finally:
        await asyncio.wait_for(service.close(), 10)
