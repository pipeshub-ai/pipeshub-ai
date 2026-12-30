"""Whose provider prompt cache a run uses is the person it speaks for, never the identity the agent runs as.

A service caller (a chat bot signed in as a service account) relays many people to the same service agent. Keyed by
the account, all of them would share one cache key and one salt, and so one cache. Each person the caller names gets
their own. The scope is built the way a request builds it: ``cache_principal`` as the agent route calls it, the chat
state, the run's ``AgentContext`` and the factory's ``cache_scope_for``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.factory import cache_scope_for
from app.agents.agent_loop.prompt_cache import scope_salt
from app.agents.agent_loop.prompt_cache.principal import cache_principal
from app.modules.agents.qna.chat_state import build_initial_state

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.agent_loop_lib.transport.prompt_cache import CacheScope

BOT = {"userId": "bot-service-account", "orgId": "org-1", "isServiceAccount": True}
RELAYED = ("ana@corp.example", "ben@corp.example")


def _scope(user_context: dict[str, Any], caller_email: str | None,
           principal: Callable[[dict[str, Any], str | None], str] = cache_principal) -> CacheScope:
    chat_query = {"query": "q", "conversationId": "conv-bot", "cache_principal_id": principal(user_context, caller_email)}
    user_info = {"userId": user_context["userId"], "orgId": user_context["orgId"]}
    state = build_initial_state(
        chat_query, user_info, *(MagicMock() for _ in range(6)), "model", "key", has_sql_connector=False,
    )
    return cache_scope_for(AgentContext.from_chat_state(state))


def _apart(one: CacheScope, other: CacheScope) -> bool:
    """Neither the routing key nor the salt is shared."""
    return one.key(8) != other.key(8) and scope_salt(one) != scope_salt(other)


def test_people_relayed_by_one_service_caller_never_share_a_cache() -> None:
    ana, ben = (_scope(BOT, email) for email in RELAYED)
    assert _apart(ana, ben)
    # The same person through the bot keeps one cache across requests.
    assert _scope(BOT, RELAYED[0]).key(8) == ana.key(8)
    assert scope_salt(_scope(BOT, RELAYED[0])) == scope_salt(ana)


def test_mutant_keyed_by_the_service_account_is_caught() -> None:
    """Negative control: keyed by the identity the run is made under, the relayed people collapse into one cache."""
    def as_the_account(user_context: dict[str, Any], _caller_email: str | None) -> str:
        return f"user:{user_context['userId']}"

    ana, ben = (_scope(BOT, email, as_the_account) for email in RELAYED)
    assert not _apart(ana, ben)


def test_a_signed_in_person_is_their_own_principal_and_a_name_in_the_body_changes_nothing() -> None:
    person = {"userId": "user-ana", "orgId": "org-1"}
    assert _apart(_scope(person, None), _scope({**person, "userId": "user-ben"}, None))
    # Only a service caller speaks for someone else; a person's own request is theirs whatever it names.
    assert _scope(person, RELAYED[1]).key(8) == _scope(person, None).key(8)


def test_a_service_caller_that_names_nobody_shares_nothing_with_a_person() -> None:
    account = _scope(BOT, None)
    assert _apart(account, _scope(BOT, RELAYED[0]))
    assert _apart(account, _scope({"userId": "bot-service-account", "orgId": "org-1"}, None))
