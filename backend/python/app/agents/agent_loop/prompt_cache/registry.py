"""Which ``CacheStrategy`` a LangChain chat model gets.

Matched on class names in the model's MRO, as ``_supports_multipart_tool_result``
does, so no provider package has to be installed for this module to import and
a subclass resolves to its family. Anything unmatched gets ``NoCacheStrategy``:
an unknown provider is never sent a parameter it may reject.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.transport.prompt_cache import (
    REJECTED_CACHE_PARAMS,
    CacheScope,
    PromptCacheSettings,
    anthropic_top_level_allowed,
    cache_params_allowed,
    openai_cache_plan,
)
from app.agents.agent_loop.prompt_cache.strategies import (
    AnthropicCacheStrategy,
    BedrockCacheStrategy,
    NoCacheStrategy,
    OpenAICacheStrategy,
)
from app.ai_mode.cache_params import (
    SaltSecretMissing,
    cache_scope_line,
    random_cache_scope_line,
)
from harness_core.security.derived_keys import SecretKeyRingError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from app.agents.agent_loop.prompt_cache.strategies import CacheStrategy

# Bedrock models that take cache points: Claude 3.5 Haiku, 3.7 Sonnet and every
# Claude 4+ (tools, system, messages); Nova (system and messages only). Older
# models reject the field, so they are matched out rather than tried.
_BEDROCK_CLAUDE = re.compile(r"anthropic\.claude-(3-7-sonnet|3-5-haiku|(opus|sonnet|haiku)-\d)", re.IGNORECASE)
_BEDROCK_NOVA = re.compile(r"amazon\.nova-(micro|lite|pro|premier)", re.IGNORECASE)


@dataclass(frozen=True)
class CacheTarget:
    """The model and endpoint a strategy is chosen for, and the identity a
    rejected cache parameter is remembered under."""

    family: str
    model: str
    base_url: str | None


def cache_target(chat_model: Any, model_name: str = "") -> CacheTarget:  # noqa: ANN401 - any LangChain chat model
    names = {cls.__name__ for cls in type(chat_model).__mro__}
    if "ChatAnthropic" in names:
        return CacheTarget(
            "anthropic", _first(model_name, getattr(chat_model, "model", None)),
            getattr(chat_model, "anthropic_api_url", None),
        )
    if "ChatBedrockConverse" in names:
        return CacheTarget(
            "bedrock",
            _first(getattr(chat_model, "base_model_id", None), getattr(chat_model, "model_id", None), model_name),
            getattr(chat_model, "endpoint_url", None) or getattr(chat_model, "region_name", None),
        )
    if "AzureChatOpenAI" in names:
        # ``model_name`` is None on AzureChatOpenAI; the deployment is all it knows.
        return CacheTarget(
            "openai",
            _first(model_name, getattr(chat_model, "model_name", None), getattr(chat_model, "deployment_name", None)),
            getattr(chat_model, "azure_endpoint", None),
        )
    if names & {"BaseChatOpenAI", "ChatOpenAI"}:
        # A subclass for another provider (ChatXAI) keeps its endpoint off
        # `openai_api_base`; the client it built knows where it sends.
        return CacheTarget(
            "openai", _first(model_name, getattr(chat_model, "model_name", None)),
            _first(getattr(chat_model, "openai_api_base", None), _client_base_url(chat_model)) or None,
        )
    return CacheTarget("none", model_name, None)


def cache_strategy_for(
    chat_model: Any,  # noqa: ANN401 - any LangChain chat model
    *,
    model_name: str = "",
    settings: PromptCacheSettings,
    scope: CacheScope,
    tail: bool = True,
) -> CacheStrategy:
    """``tail``: the request's last block ends in a breakpoint, for prompts a
    later call extends (a conversation, an agent run).

    Every strategy, ``NoCacheStrategy`` included, opens the system prompt with
    the scope's salt: a provider sent no cache parameter may still cache
    prefixes on its own."""
    target = cache_target(chat_model, model_name)
    try:
        salt = model_scope_salt(chat_model, scope)
    except (SaltSecretMissing, SecretKeyRingError):
        # No salt can be derived (the deployment secret is missing or unusable). No cache parameter, and a random
        # line first: a provider that caches prefixes on its own would otherwise serve one person's prefix to another.
        return NoCacheStrategy(random_cache_scope_line())
    if not settings.enabled or not cache_params_allowed(target.model, target.base_url):
        return NoCacheStrategy(salt)
    build = _BUILDERS.get(target.family)
    if build is None:
        return NoCacheStrategy(salt)
    refused = REJECTED_CACHE_PARAMS.refused(target.model, target.base_url)
    return build(target, settings, scope, tail=tail, salt=salt).without(refused)


def scope_salt(scope: CacheScope) -> str:
    """The line that opens the system prompt of a request cached under ``scope``:
    keyed to its person, or to its org for a fixed prompt with no person (``family``).
    None for a scope that names neither (a caller that sets each call's key
    itself). Raises ``SaltSecretMissing`` without the deployment secret."""
    if not (scope.principal_id or scope.family):
        return ""
    return cache_scope_line(scope.org_id, scope.principal_id)


def model_scope_salt(
    chat_model: Any,  # noqa: ANN401 - any LangChain chat model
    scope: CacheScope,
) -> str:
    """``scope_salt`` for a request to ``chat_model``. None for a local model
    server in a Private mode: its requests carry the conversation salt and the
    org's (``app.ai_mode.cache_params``), which already keep conversations apart
    there while letting them share the stable block the org declared."""
    from app.ai_mode.local_wire import local_runtime_async_client

    if local_runtime_async_client(chat_model) is not None:
        return ""
    return scope_salt(scope)


def family_cache_strategy(
    chat_model: Any,  # noqa: ANN401 - any LangChain chat model
    *,
    family: str,
    org_id: str,
    shard_key: str | None,
    model_name: str = "",
    tail: bool = False,
) -> CacheStrategy:
    """The strategy for a fixed prompt sent once or a few times per record (an
    indexing prompt). Records spread over the org's shards by ``shard_key``, and
    every shard of ``family`` shares that prompt's static prefix.

    ``tail``: off unless a later call extends the request (an agent's turns over
    one record). A record's content is otherwise sent once: a breakpoint after it
    would write it to the provider's cache at a premium and never read it back."""
    return cache_strategy_for(
        chat_model, model_name=model_name, settings=PromptCacheSettings.from_env(),
        scope=CacheScope(org_id, shard_key, family), tail=tail,
    )


def forget_cache_params(
    chat_model: Any,  # noqa: ANN401 - any LangChain chat model
    model_name: str = "",
    *,
    params: Iterable[str],
) -> None:
    """Stop sending ``params``, the cache parameters the provider refused, to
    this model and endpoint for the life of the process. Required, so a
    refusal of one parameter is never recorded as a refusal of every one."""
    target = cache_target(chat_model, model_name)
    REJECTED_CACHE_PARAMS.record(target.model, target.base_url, params)


def _anthropic(
    target: CacheTarget, settings: PromptCacheSettings, _scope: CacheScope, *, tail: bool, salt: str,
) -> CacheStrategy:
    return AnthropicCacheStrategy(
        settings.breakpoint, top_level=anthropic_top_level_allowed(target.base_url), tail=tail, salt=salt,
    )


def _bedrock(
    target: CacheTarget, _settings: PromptCacheSettings, _scope: CacheScope, *, tail: bool, salt: str,
) -> CacheStrategy:
    if _BEDROCK_CLAUDE.search(target.model):
        return BedrockCacheStrategy(cache_tools=True, tail=tail, salt=salt)
    if _BEDROCK_NOVA.search(target.model):
        return BedrockCacheStrategy(cache_tools=False, tail=tail, salt=salt)
    return NoCacheStrategy(salt)


def _openai(
    target: CacheTarget, settings: PromptCacheSettings, scope: CacheScope, *, tail: bool, salt: str,
) -> CacheStrategy:
    plan = openai_cache_plan(model=target.model, base_url=target.base_url, settings=settings, scope=scope, salt=salt)
    return OpenAICacheStrategy(plan, tail=tail) if plan else NoCacheStrategy(salt)


_BUILDERS: dict[str, Callable[..., CacheStrategy]] = {
    "anthropic": _anthropic,
    "bedrock": _bedrock,
    "openai": _openai,
}


def _first(*values: str | None) -> str:
    return next((value for value in values if value), "")


def _client_base_url(chat_model: Any) -> str | None:  # noqa: ANN401 - any LangChain chat model
    base_url = getattr(getattr(chat_model, "root_client", None), "base_url", None)
    return str(base_url) if base_url else None
