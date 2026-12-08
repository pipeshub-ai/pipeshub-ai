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


STABLE = "You answer from the evidence only. Cite every claim."


def _turn(request: str, sender: str) -> list[dict]:
    """A chat request as the agent builds it: the stable block, then the turn's own content in the same message."""
    return [
        {"role": "system", "content": f"{STABLE}\n\n## Current request\n{request}\n\n## Sender\n{sender}"},
        {"role": "user", "content": request},
    ]


def test_people_in_one_org_share_only_the_org_salt_and_the_stable_block() -> None:
    cache_params.declare_shared_prefix(STABLE)
    with bind_call_context(_chat(user="alice", conversation="c1")):
        alice = _turn("the merger with ACME closes on the 14th", "Alice, finance")
        assert cache_params.salt_messages(alice, cache_params.call_salt())[0]
    with bind_call_context(_chat(user="bob", conversation="c2")):
        bob = _turn("the merger with ACME closes on the 14th", "Bob, finance")
        salted, shared = cache_params.salt_messages(bob, cache_params.call_salt())
    a, b = alice[0]["content"], bob[0]["content"]
    common = a[: next(i for i, (x, y) in enumerate(zip(a, b)) if x != y)]
    # Two salts can start with the same characters: the shared text ends at the salt's tag.
    common = common[: common.index("\n\n<conversation id=")]
    assert shared == [{"role": "system", "content": common}]
    assert common.startswith("<organization id=") and STABLE in common
    for private in ("ACME", "Alice", "Bob", "Current request"):
        assert private not in common
        assert private not in shared[0]["content"]
    assert "<conversation id=" in a.split("## Current request")[0]


def test_two_orgs_share_nothing_of_the_same_stable_block() -> None:
    cache_params.declare_shared_prefix(STABLE)
    contents = []
    for org in ("org-1", "org-2"):
        with bind_call_context(_chat(org=org)):
            messages = _turn("q", "s")
            cache_params.salt_messages(messages, cache_params.call_salt())
            contents.append(messages[0]["content"])
    a, b = contents
    common = a[: next(i for i, (x, y) in enumerate(zip(a, b)) if x != y)]
    assert STABLE[:10] not in common


@pytest.mark.parametrize("declared", [None, "Some other prompt"], ids=["none-declared", "not-this-prompt"])
def test_a_request_without_its_stable_block_named_is_salted_first_and_shares_nothing(declared: str | None) -> None:
    cache_params.declare_shared_prefix(declared or "")
    with bind_call_context(_chat()):
        messages = _turn("secret question", "Alice")
        salted, shared = cache_params.salt_messages(messages, "s")
    assert salted and shared is None
    assert messages[0]["content"].startswith("<conversation id=s/>\n" + STABLE)


def test_without_the_deployment_secret_the_stable_block_is_not_shared() -> None:
    cache_params.declare_shared_prefix(STABLE)
    with bind_call_context(_chat()):
        cache_params.reset_for_tests()
        cache_params.declare_shared_prefix(STABLE)
        import os

        os.environ.pop("SECRET_KEY", None)
        messages = _turn("q", "s")
        salted, shared = cache_params.salt_messages(messages, "s")
    assert salted and shared is None and messages[0]["content"].startswith("<conversation id=s/>")


def test_an_image_first_message_gets_the_salt_before_the_image() -> None:
    messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}},
                                             {"type": "text", "text": "what is this"}]}]
    assert cache_params.salt_messages(messages, "s") == (True, None)
    assert messages[0]["content"][0] == {"type": "text", "text": "<conversation id=s/>\n"}
    assert messages[0]["content"][1]["type"] == "image_url"


def test_an_empty_request_cannot_carry_a_salt() -> None:
    assert cache_params.salt_messages([], "s") == (False, None)


def test_the_system_prompt_strategy_names_its_stable_block_and_sends_what_it_sent_before() -> None:
    from app.agents.agent_loop.prompt_cache.strategies import CacheStrategy

    cache_params.declare_shared_prefix("")
    [message] = CacheStrategy().system(STABLE, "volatile part")
    assert message.content == STABLE + "\n\nvolatile part"
    assert cache_params._SHARED.get() == STABLE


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
