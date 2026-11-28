"""Who counts as a person acting as themself, where the edition runs every agent only as the identified caller."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from app import edition
from app.api.middlewares.auth import SERVICE_IDENTITY_CLAIM
from app.api.middlewares.person_caller import (
    NOT_A_PERSON_DETAIL,
    acts_as_a_person,
    refuse_unless_a_person,
)
from app.api.middlewares.token_policy import (
    SERVICE_TOKEN_APP_CLIENT_ID_PREFIX,
    AuthTokenType,
)

PERSON = {"userId": "u-1", "orgId": "org-1"}
NOT_A_PERSON: dict[str, dict[str, Any] | None] = {
    "service token": {**PERSON, "token_type": AuthTokenType.SCOPED.value},
    "client credentials": {**PERSON, "isOAuth": True, SERVICE_IDENTITY_CLAIM: False},
    "client credentials for a service account": {**PERSON, "isOAuth": True, SERVICE_IDENTITY_CLAIM: True},
    "client credentials naming no identity": {**PERSON, "isOAuth": True, "client_id": PERSON["userId"]},
    "service account": {**PERSON, "isServiceAccount": True},
    # a service account's own OAuth token: its userId is the account, its client the org's service-token client, no act
    "a service account's own token": {**PERSON, "isOAuth": True, "client_id": f"{SERVICE_TOKEN_APP_CLIENT_ID_PREFIX}org-1",
                                      "oauthClientId": f"{SERVICE_TOKEN_APP_CLIENT_ID_PREFIX}org-1",
                                      "oauthScopes": ["conversation:chat"]},
    "a service account's own token, client id alone": {**PERSON, "isOAuth": True,
                                                       "client_id": f"{SERVICE_TOKEN_APP_CLIENT_ID_PREFIX}org-1"},
    "a service account's own token with an empty act": {**PERSON, "isOAuth": True, "act": {},
                                                        "oauthClientId": f"{SERVICE_TOKEN_APP_CLIENT_ID_PREFIX}org-1"},
    "no org": {"userId": "u-1"},
    "no user": {"orgId": "org-1"},
    "nobody": None,
}


def test_a_person_and_their_own_tokens_act_as_a_person() -> None:
    assert acts_as_a_person(PERSON)
    assert acts_as_a_person({**PERSON, "isOAuth": True, "oauthScopes": ["agent:execute"]})
    assert acts_as_a_person({**PERSON, "isOAuth": True, "client_id": "client-app-1"})
    # a token a service account was allowed to use for this person: delegated (``act``), so the person's
    assert acts_as_a_person({**PERSON, "isOAuth": True, "client_id": f"{SERVICE_TOKEN_APP_CLIENT_ID_PREFIX}org-1",
                             "oauthClientId": f"{SERVICE_TOKEN_APP_CLIENT_ID_PREFIX}org-1", "act": {"sub": "svc-account-1"}})


def test_the_service_token_client_prefix_is_nodes() -> None:
    """Node mints a service account's tokens on this client; the two values are one."""
    import re
    from pathlib import Path

    constants = Path(__file__).resolve().parents[5] / "nodejs/apps/src/modules/oauth_provider/constants/constants.ts"
    [value] = re.findall(r"export const SERVICE_TOKEN_APP_CLIENT_ID_PREFIX = '([^']*)'", constants.read_text(encoding="utf-8"))
    assert value == SERVICE_TOKEN_APP_CLIENT_ID_PREFIX


@pytest.mark.parametrize("who", list(NOT_A_PERSON))
def test_everyone_else_is_refused_where_agents_run_as_the_caller(monkeypatch: pytest.MonkeyPatch, who: str) -> None:
    assert not acts_as_a_person(NOT_A_PERSON[who])
    monkeypatch.setattr(edition, "AGENTS_RUN_AS_THE_CALLER", True)
    with pytest.raises(HTTPException) as refused:
        refuse_unless_a_person(NOT_A_PERSON[who])
    assert refused.value.status_code == 403
    refuse_unless_a_person(PERSON)


@pytest.mark.parametrize("who", list(NOT_A_PERSON))
def test_with_the_switch_off_nobody_is_refused_here(monkeypatch: pytest.MonkeyPatch, who: str) -> None:
    monkeypatch.setattr(edition, "AGENTS_RUN_AS_THE_CALLER", False)
    refuse_unless_a_person(NOT_A_PERSON[who])


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
async def test_the_chat_routes_refuse_a_service_accounts_own_token_where_agents_run_as_the_caller(
    monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    """The route's own dependencies, as a request runs them: the scope admits the token (it may carry conversation:chat),
    the person check refuses it; a token delegated to the person on that client is served."""
    from types import SimpleNamespace

    from app.api.routes.chatbot import router

    monkeypatch.setattr(edition, "AGENTS_RUN_AS_THE_CALLER", True)
    client = f"{SERVICE_TOKEN_APP_CLIENT_ID_PREFIX}org-1"
    own = {**PERSON, "isOAuth": True, "client_id": client, "oauthClientId": client, "oauthScopes": ["conversation:chat"]}
    [route] = [r for r in router.routes if getattr(r, "path", "") == path and "POST" in getattr(r, "methods", ())]

    from app.api.middlewares.auth import AUTH_POLICY_ATTR
    from app.api.middlewares.person_caller import require_a_person

    # the scope check and the person check; the route's other dependencies read the app, not who is asking
    checks = [d.call for d in route.dependant.dependencies
              if getattr(d.call, AUTH_POLICY_ATTR, None) is not None or d.call is require_a_person]
    assert require_a_person in checks

    async def run(user: dict[str, Any]) -> None:
        for check in checks:
            await check(SimpleNamespace(state=SimpleNamespace(user=user)))

    with pytest.raises(HTTPException) as refused:
        await run(own)
    assert refused.value.status_code == 403
    assert refused.value.detail == NOT_A_PERSON_DETAIL
    await run({**own, "act": {"sub": "svc-account-1"}})
