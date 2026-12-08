"""Probe a local chat endpoint for what it can serve, store the answer, and size Private-mode calls from it.

The probe reads llama.cpp's ``/props`` (context per slot, slot count, model, build), else ``/v1/models`` (vLLM's
``max_model_len``). It never reads ``/slots``, which can expose other conversations' prompts. It runs when an admin's
health check of a local model passes, and in the background when a stored answer is missing or stale, never in the
path of a chat call: a call reads only the stored answer.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final, cast

from app.ai_mode.budget import (
    STARTING_BUDGETS,
    THINKING_TOKENS_BY_EFFORT,
    EndpointBudget,
)
from app.ai_mode.caps import CAPS_MAX_AGE_S, CapsStore, EndpointCaps, endpoint_key
from app.ai_mode.provider_targets import entry_is_local, target_address
from app.utils.logging_fields import log_once

if TYPE_CHECKING:
    import httpx

    from app.ai_mode.contract import AiMode

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_S: Final = 5.0
# A stored answer older than this is refreshed in the background; it is still used meanwhile.
STALE_AFTER_S: Final = 15 * 60.0
# Tokens kept free in a slot besides the prompt and the answer (template tokens, a tool call's framing).
CONTEXT_MARGIN_TOKENS: Final = 128
MIN_PROMPT_TOKENS: Final = 1_024
_CHAT_BUCKETS: Final = ("llm", "slm", "reasoning", "multiModal")


def _root(url: str) -> str:
    """The server root of an OpenAI-compatible base URL (``…/v1`` dropped)."""
    base = url.rstrip("/")
    return base[: -len("/v1")] if base.endswith("/v1") else base


def _models_url(url: str) -> str:
    return f"{_root(url)}/v1/models"


def caps_from_props(props: Mapping[str, Any], now: float) -> EndpointCaps | None:
    settings = props.get("default_generation_settings")
    if not isinstance(settings, Mapping) and "total_slots" not in props:
        return None
    n_ctx = settings.get("n_ctx") if isinstance(settings, Mapping) else None
    slots = props.get("total_slots")
    alias = props.get("model_alias")
    build = props.get("build_info")
    return EndpointCaps(
        server_kind="llama_cpp",
        n_ctx_per_slot=n_ctx if isinstance(n_ctx, int) and n_ctx > 0 else None,
        total_slots=slots if isinstance(slots, int) and slots > 0 else None,
        model=alias.rsplit("/", 1)[-1] if isinstance(alias, str) else None,
        build=build if isinstance(build, str) else None,
        probed_at=now,
    )


def caps_from_models(listing: Mapping[str, Any], now: float, model: str | None = None) -> EndpointCaps:
    """The listed ``model``'s answer. A listing of one model is that model's (a server may list it under an alias);
    among several, a model not listed has no known context."""
    data = listing.get("data")
    items = [cast("Mapping[str, Any]", d) for d in data if isinstance(d, Mapping)] if isinstance(data, list) else []
    chosen = next((d for d in items if d.get("id") == model), None) if model else None
    if chosen is None and items and (model is None or len(items) == 1):
        chosen = items[0]
    first = chosen or {}
    max_len = first.get("max_model_len")
    vllm = first.get("owned_by") == "vllm" or isinstance(max_len, int)
    model = first.get("id")
    return EndpointCaps(
        server_kind="vllm" if vllm else "openai_compatible",
        n_ctx_per_slot=max_len if isinstance(max_len, int) and max_len > 0 else None,
        total_slots=None,
        model=model if isinstance(model, str) else None,
        build=None,
        probed_at=now,
    )


def _json(response: httpx.Response) -> Any:  # noqa: ANN401 - whatever the server answered
    """The answer's JSON; None for a body that is not JSON (an HTML page at that path), which is an unusable answer."""
    try:
        return response.json()
    except ValueError:
        return None


def _configured_model(entry: Mapping[str, Any] | None) -> str | None:
    """The model a chat model entry calls: the first name its ``configuration.model`` holds."""
    from app.utils.aimodels import iter_model_names

    names = iter_model_names(entry.get("configuration")) if entry is not None else []
    return names[0] if names else None


def _probe_client(url: str, entry: Mapping[str, Any] | None) -> httpx.AsyncClient:
    """A client for probing a local model: never through an ``HTTP(S)_PROXY``, and with the model client's own guard,
    so a name that resolves outside the network gets no connection (and no key). Refuses an entry that is not local."""
    import httpx

    from app.ai_mode.guard import (
        GUARD_MARKER,
        NOT_LOCAL,
        LocalityRefused,
        guard_http_client,
    )
    from app.utils.aimodels import require_allowed_endpoint
    from app.utils.model_egress import guard_httpx_client

    require_allowed_endpoint(url)
    client = httpx.AsyncClient(timeout=PROBE_TIMEOUT_S, trust_env=False)
    guard_httpx_client(client, url)
    provider = entry.get("provider") if entry is not None else None
    guarded = entry is not None and guard_http_client(client, "llm", str(provider or ""), entry)
    if not (guarded and getattr(client, GUARD_MARKER, False) is True):
        raise LocalityRefused(NOT_LOCAL)
    return client


async def probe_endpoint(
    url: str, api_key: str | None = None, *, entry: Mapping[str, Any] | None = None,
    client: httpx.AsyncClient | None = None, now: float | None = None, model: str | None = None,
) -> EndpointCaps | None:
    """What the server at ``url`` (the local model ``entry``'s endpoint) says it can serve; None when it answers
    neither ``/props`` nor ``/v1/models``. Raises on a transport failure (the server is down: nothing is stored)."""
    from app.ai_mode.guard import bundled_server_key

    stamp = time.time() if now is None else now
    key = bundled_server_key(url) or api_key
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    owned = client is None
    http = client or _probe_client(url, entry)
    try:
        response = await http.get(f"{_root(url)}/props", headers=headers)
        if response.status_code == 200:
            body = _json(response)
            caps = caps_from_props(body, stamp) if isinstance(body, Mapping) else None
            if caps is not None:
                return caps
        response = await http.get(_models_url(url), headers=headers)
        if response.status_code != 200:
            return None
        body = _json(response)
        return caps_from_models(body, stamp, model) if isinstance(body, Mapping) else None
    finally:
        if owned:
            await http.aclose()


def _endpoint_and_key(entry: Mapping[str, Any]) -> tuple[str, str | None] | None:
    if not entry_is_local("llm", entry):
        return None
    address = target_address("llm", entry.get("provider"), entry.get("configuration"))
    if not isinstance(address, str) or not address:
        return None
    configuration = entry.get("configuration")
    key = configuration.get("apiKey") if isinstance(configuration, Mapping) else None
    return address, key if isinstance(key, str) and key else None


async def probe_and_store(config_service: Any, entry: Mapping[str, Any]) -> EndpointCaps | None:  # noqa: ANN401
    """Probe a local chat model's endpoint and store what it serves. A model that is not local is never probed.
    After a probe of llama.cpp, each slot's shared prefix is warmed again."""
    target = _endpoint_and_key(entry)
    if target is None:
        return None
    url, api_key = target
    model = _configured_model(entry)
    caps = await probe_endpoint(url, api_key, entry=entry, model=model)
    if caps is None:
        return None
    if not await CapsStore(config_service).put(url, caps, model) and log_once("ai_mode.endpoint_caps_unstored"):
        # This service may only read the key (the query service stores it): the answer is kept in memory instead.
        logger.warning("ai_mode.endpoint_caps_unstored", extra={"server_kind": caps.server_kind})
    logger.info(
        "ai_mode.endpoint_probed",
        extra={"server_kind": caps.server_kind, "n_ctx_per_slot": caps.n_ctx_per_slot, "total_slots": caps.total_slots},
    )
    from app.ai_mode.local_wire import warm_endpoint

    await warm_endpoint(url, api_key, caps)
    return caps


_in_flight: set[str] = set()


def refresh_in_background(config_service: Any, entry: Mapping[str, Any]) -> bool:  # noqa: ANN401
    """Start one detached probe of ``entry``'s endpoint unless one is running. False when nothing was started."""
    from app.core.org_context import spawn_detached
    from app.utils import error_class

    target = _endpoint_and_key(entry)
    if target is None:
        return False
    key = endpoint_key(target[0])
    if key in _in_flight:
        return False
    _in_flight.add(key)
    frozen = dict(entry)

    async def run() -> None:
        try:
            await asyncio.wait_for(probe_and_store(config_service, frozen), PROBE_TIMEOUT_S * 3)
        except Exception as exc:
            error_class.log_failure(logger, "ai_mode.endpoint_probe_failed", exc, include_error_text=False)
        finally:
            _in_flight.discard(key)

    try:
        spawn_detached(run(), name="ai-mode-probe")
    except RuntimeError:
        _in_flight.discard(key)
        return False
    return True


def budget_from_caps(mode: str, caps: EndpointCaps | None) -> EndpointBudget | None:
    """What one call may use on an endpoint with ``caps``: the slot's context minus the answer, the thinking an asker
    may choose, and a margin. None when the endpoint's context is unknown."""
    if caps is None or caps.n_ctx_per_slot is None:
        return None
    start = STARTING_BUDGETS.get(mode) or STARTING_BUDGETS["cpu"]
    n_ctx = caps.n_ctx_per_slot
    output = start.max_output_tokens or 1_000
    if n_ctx - output - CONTEXT_MARGIN_TOKENS < MIN_PROMPT_TOKENS:
        output = max(64, n_ctx // 4)
    left = max(0, n_ctx - output - CONTEXT_MARGIN_TOKENS)
    # Reserved on every call, chosen or not, so the prompt a turn is shaped for never depends on the choice.
    thinking = min(start.thinking_tokens or max(THINKING_TOKENS_BY_EFFORT.values()), max(0, left - MIN_PROMPT_TOKENS))
    prompt = left - thinking
    return EndpointBudget(
        max_prompt_tokens=prompt,
        evidence_tokens=prompt // 2,
        history_tokens=prompt // 2,
        max_output_tokens=output,
        call_timeout_s=None,
        thinking_tokens=thinking,
    )


def _find_entry(ai_models: Mapping[str, Any], model_key: str | None) -> Mapping[str, Any] | None:
    entries = [
        cast("Mapping[str, Any]", e)
        for bucket in _CHAT_BUCKETS
        for e in (ai_models.get(bucket) or [])
        if isinstance(e, Mapping)
    ]
    if model_key:
        return next((e for e in entries if e.get("modelKey") == model_key), None)
    llm = [cast("Mapping[str, Any]", e) for e in (ai_models.get("llm") or []) if isinstance(e, Mapping)]
    return next((e for e in llm if e.get("isDefault")), llm[0] if llm else None)


class CapsBudgetProbe:
    """``BudgetProbe`` over the stored endpoint answers: what the endpoint serving ``model_key`` (else the default
    chat model) can take. A missing or stale answer starts a background probe; the call keeps the mode's starting
    budget until it lands."""

    def __init__(self, config_service: Any) -> None:  # noqa: ANN401 - the process's ConfigurationService
        self._config = config_service
        self._store = CapsStore(config_service)

    async def probed(self, mode: AiMode, model_key: str | None) -> EndpointBudget | None:
        from app.config.constants.service import config_node_constants

        try:
            document = await self._config.get_config(
                config_node_constants.AI_MODELS.value, use_cache=True, max_age_seconds=CAPS_MAX_AGE_S
            )
        except Exception:
            return None
        entry = _find_entry(document, model_key) if isinstance(document, Mapping) else None
        target = _endpoint_and_key(entry) if entry is not None else None
        if entry is None or target is None:
            return None
        return await self.for_endpoint(mode, target[0], entry=entry)

    async def for_endpoint(
        self, mode: str, url: str, *, entry: Mapping[str, Any] | None = None
    ) -> EndpointBudget | None:
        try:
            caps = await self._store.get(url, _configured_model(entry))
        except Exception:
            return None
        if entry is not None and (caps is None or caps.age_s() > STALE_AFTER_S):
            refresh_in_background(self._config, entry)
        return budget_from_caps(mode, caps)
