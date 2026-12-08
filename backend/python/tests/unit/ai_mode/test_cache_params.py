"""The conversation salt and the request fields a Private-mode chat call carries.

The salt keeps conversations from reusing each other's cached prompt on a shared local server. It is stable only for
a conversation's main answer call (so that conversation's own history stays cached) and random for everything else.
"""

from __future__ import annotations

import secrets

import pytest

from app.ai_mode import cache_params
from app.services.model_identity.call_context import ModelCallContext, bind_call_context
from app.services.model_identity.principal import service_principal, user_principal
from app.services.model_identity.workload import Workload
from harness_core.kernel.core.usage_source import llm_usage_source
from tests.support.ai_mode_world import without_deployment_secret


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()


def _chat(user: str = "u1", org: str = "org-1", conversation: str | None = "conv-1") -> ModelCallContext:
    return ModelCallContext(
        principal=user_principal({"userId": user, "orgId": org}), workload=Workload.CHAT, conversation_id=conversation
    )


def test_the_main_answer_of_a_conversation_gets_the_same_salt_every_call() -> None:
    with bind_call_context(_chat()):
        first = cache_params.call_salt()
    with bind_call_context(_chat()):
        assert cache_params.call_salt() == first
    assert len(first) == cache_params.SALT_HEX_CHARS


def test_two_askers_in_one_conversation_get_different_salts() -> None:
    with bind_call_context(_chat(user="alice")):
        alice = cache_params.call_salt()
    with bind_call_context(_chat(user="bob")):
        bob = cache_params.call_salt()
    assert alice != bob


def test_other_orgs_and_conversations_get_different_salts() -> None:
    with bind_call_context(_chat()):
        base = cache_params.call_salt()
    with bind_call_context(_chat(org="org-2")):
        assert cache_params.call_salt() != base
    with bind_call_context(_chat(conversation="conv-2")):
        assert cache_params.call_salt() != base


def test_unbound_calls_get_fresh_random_salts() -> None:
    assert cache_params.call_salt() != cache_params.call_salt()


def test_a_call_without_a_conversation_gets_a_random_salt() -> None:
    """Includes the harness identity fallback, which binds a principal and a workload and nothing else."""
    with bind_call_context(_chat(conversation=None)):
        assert cache_params.call_salt() != cache_params.call_salt()
    fallback = ModelCallContext(principal=user_principal({"userId": "u1", "orgId": "org-1"}), workload=Workload.AGENT)
    with bind_call_context(fallback):
        assert cache_params.call_salt() != cache_params.call_salt()


def test_side_calls_and_service_calls_get_random_salts() -> None:
    with bind_call_context(_chat()), llm_usage_source("planner"):
        assert cache_params.call_salt() != cache_params.call_salt()
    service = ModelCallContext(principal=service_principal(org_id="org-1"), workload=Workload.INDEXING,
                               conversation_id="conv-1")
    with bind_call_context(service):
        assert cache_params.call_salt() != cache_params.call_salt()


def test_no_secret_means_no_stable_salt(monkeypatch: pytest.MonkeyPatch) -> None:
    without_deployment_secret(monkeypatch)
    monkeypatch.delenv("SECRET_KEY_FILE", raising=False)
    cache_params.reset_for_tests()
    with bind_call_context(_chat()), pytest.raises(cache_params.SaltSecretMissing):
        cache_params.call_salt()


def test_the_salt_line_goes_first_in_the_first_user_message_only() -> None:
    messages = [
        {"role": "system", "content": "static"},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "second question"},
    ]
    assert cache_params.add_salt(messages, "abc")
    assert messages[0] == {"role": "system", "content": "static"}
    assert messages[1]["content"] == "<conversation id=abc/>\nfirst question"
    assert messages[3]["content"] == "second question"


def test_history_that_starts_at_turn_three_is_salted_on_the_first_message_sent() -> None:
    """Compaction drops whole oldest turns: the salt goes on the first user message actually in the request."""
    messages = [
        {"role": "system", "content": "static"},
        {"role": "user", "content": "turn three"},
        {"role": "assistant", "content": "answer three"},
        {"role": "user", "content": "turn four"},
    ]
    cache_params.add_salt(messages, "s")
    texts = [m["content"] for m in messages]
    assert texts[1].startswith("<conversation id=s/>\n")
    assert sum(t.count("<conversation id=") for t in texts) == 1


def test_content_parts_get_the_salt_on_their_first_text_part() -> None:
    messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}},
                                             {"type": "text", "text": "what is this"}]}]
    cache_params.add_salt(messages, "s")
    assert messages[0]["content"][1]["text"] == "<conversation id=s/>\nwhat is this"


def test_no_user_message_cannot_carry_a_salt() -> None:
    messages = [{"role": "system", "content": "static"}]
    assert not cache_params.add_salt(messages, "s")
    assert messages == [{"role": "system", "content": "static"}]


def test_the_output_limit_is_only_ever_lowered() -> None:
    body = {"max_tokens": 2000, "max_completion_tokens": 100}
    cache_params.lower_output_limit(body, 500)
    assert body == {"max_tokens": 500, "max_completion_tokens": 100}
    unset: dict[str, object] = {}
    cache_params.lower_output_limit(unset, 500)
    assert unset == {"max_tokens": 500}
    untouched = {"max_tokens": 10}
    cache_params.lower_output_limit(untouched, None)
    assert untouched == {"max_tokens": 10}


def test_every_salt_carries_128_bits() -> None:
    """A salt short enough to guess or repeat would let one conversation reuse another's cached prompt."""
    draws = {cache_params.random_salt() for _ in range(10_000)}
    assert len(draws) == 10_000, "random salts repeated"
    hex_digits = set("0123456789abcdef")
    assert all(len(s) == 32 and set(s) <= hex_digits for s in draws)  # 32 hex characters: 128 bits
    stable = cache_params.stable_salt("org-1", "conv-1", "u1")
    assert len(stable) == 32 and set(stable) <= hex_digits
