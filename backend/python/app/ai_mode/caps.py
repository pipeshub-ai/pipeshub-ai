"""What the deployment's local model endpoints can serve, as far as the mode resolver and the budgets need to know.

A probe (``app/ai_mode/probe.py``) reads each local chat endpoint's server kind, context per slot and slot count and
stores them under ``/services/aiEndpointCaps``, keyed by the endpoint's address without credentials. Python owns the
key; ``/services/aiModels`` is never written from here. Nothing probed means "unknown", which clamps nothing.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, cast
from urllib.parse import urlsplit

from app import edition

if TYPE_CHECKING:
    from app.ai_mode.contract import AiMode

CardState = Literal["unknown", "available", "blocked"]
ServerKind = Literal["llama_cpp", "vllm", "openai_compatible"]

ENDPOINT_CAPS_KEY: Final = "/services/aiEndpointCaps"
CAPS_MAX_AGE_S: Final = 30.0
# Smallest context per slot each Private mode needs: its starting prompt and answer budgets, with room to spare.
MODE_MIN_SLOT_CONTEXT: Final[dict[str, int]] = {"cpu": 0, "gpu_small": 16_384, "gpu_large": 32_768}
_PRIVATE_ORDER: Final = ("cpu", "gpu_small", "gpu_large")


class EndpointCapsReader(Protocol):
    async def max_private_mode(self) -> AiMode | None:
        """The most demanding Private mode the local endpoints can serve; ``None``: unknown, so no clamp."""
        ...

    async def card_availability(self) -> dict[AiMode, CardState]:
        ...


class NullCapsReader:
    """Nothing probed: no clamp, and every card's capacity is unknown."""

    async def max_private_mode(self) -> AiMode | None:
        return None

    async def card_availability(self) -> dict[AiMode, CardState]:
        return {"cloud": "unknown", "cpu": "unknown", "gpu_small": "unknown", "gpu_large": "unknown"}


@dataclass(frozen=True)
class EndpointCaps:
    server_kind: ServerKind
    # Context of one slot (llama.cpp splits -c across its slots), or the model's context on other servers.
    n_ctx_per_slot: int | None
    # Concurrent sequences the server keeps a cache for; None when the server does not say.
    total_slots: int | None
    model: str | None
    build: str | None
    probed_at: float

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, raw: object) -> EndpointCaps | None:
        if not isinstance(raw, dict):
            return None
        data = cast("dict[str, Any]", raw)
        kind = data.get("server_kind")
        if kind not in ("llama_cpp", "vllm", "openai_compatible"):
            return None
        probed_at = data.get("probed_at")
        return cls(
            server_kind=kind,
            n_ctx_per_slot=_positive_int(data.get("n_ctx_per_slot")),
            total_slots=_positive_int(data.get("total_slots")),
            model=data.get("model") if isinstance(data.get("model"), str) else None,
            build=data.get("build") if isinstance(data.get("build"), str) else None,
            probed_at=float(probed_at) if isinstance(probed_at, (int, float)) else 0.0,
        )

    def age_s(self, now: float | None = None) -> float:
        return (time.time() if now is None else now) - self.probed_at

    def serves(self, mode: str) -> bool:
        need = MODE_MIN_SLOT_CONTEXT.get(mode)
        return need is not None and (self.n_ctx_per_slot or 0) >= need


def _positive_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def endpoint_key(url: str) -> str:
    """The endpoint as stored and leased: scheme, host, port and path, lower-cased host, without credentials, query,
    a trailing slash or a trailing ``/v1``, so ``http://llm:8080/v1`` and ``http://LLM:8080/`` are one endpoint."""
    parts = urlsplit(url if "://" in url else f"http://{url}")
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    path = parts.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[: -len("/v1")]
    netloc = f"{host}:{port}" if port is not None else host
    return f"{parts.scheme.lower()}://{netloc}{path}"


def caps_key(url: str, model: str | None = None) -> str:
    """Where an endpoint's answer is stored: the endpoint, and for a server that lists several models (vLLM, a gateway)
    the model too (``<endpoint>#<model>``), since each model has its own context."""
    base = endpoint_key(url)
    return f"{base}#{model}" if model else base


# Answers this process probed but could not store (a service with read-only access to the key, or a failed write): read
# here as if stored, so the probe is not repeated on every call until they go stale.
_unstored: dict[str, EndpointCaps] = {}


class CapsStore:
    """Reads and writes ``/services/aiEndpointCaps``. Writes are read-modify-write without compare-and-set: two
    probes finishing together can drop one result, which the next probe restores."""

    def __init__(self, config_service: Any) -> None:  # noqa: ANN401 - the process's ConfigurationService
        self._config = config_service

    async def all(self) -> dict[str, EndpointCaps]:
        raw = await self._config.get_config(ENDPOINT_CAPS_KEY, use_cache=True, max_age_seconds=CAPS_MAX_AGE_S)
        endpoints = raw.get("endpoints") if isinstance(raw, dict) else None
        found: dict[str, EndpointCaps] = {}
        for key, value in cast("dict[str, object]", endpoints if isinstance(endpoints, dict) else {}).items():
            caps = EndpointCaps.from_json(value)
            if caps is not None:
                found[key] = caps
        for key, caps in list(_unstored.items()):
            if key not in found or found[key].probed_at < caps.probed_at:
                found[key] = caps
        return found

    async def get(self, url: str, model: str | None = None) -> EndpointCaps | None:
        """``model``'s answer at ``url``, else the endpoint's own (llama.cpp's ``/props``, one model per server)."""
        found = await self.all()
        return (found.get(caps_key(url, model)) if model else None) or found.get(endpoint_key(url))

    async def put(self, url: str, caps: EndpointCaps, model: str | None = None) -> bool:
        """Store ``caps`` for ``model`` at ``url``; a llama.cpp answer is the whole server's, stored for the endpoint.
        False (or the read's error) when it was not stored: this process then keeps it in memory instead."""
        key = caps_key(url, None if caps.server_kind == "llama_cpp" else model)
        _unstored[key] = caps
        current = await self._config.get_config(ENDPOINT_CAPS_KEY, use_cache=False, raise_on_error=True)
        document = dict(current) if isinstance(current, dict) else {}
        endpoints = dict(document.get("endpoints") or {}) if isinstance(document.get("endpoints"), dict) else {}
        endpoints[key] = caps.to_json()
        document["endpoints"] = endpoints
        document["version"] = 1
        try:
            # Kept in this process's cache: a store read that fails right after still answers these caps.
            stored = await edition.save_config_record(self._config, ENDPOINT_CAPS_KEY, document, keep_in_cache=True)
        except ConnectionError:  # a write the store refused: kept in memory, as a False from the store was
            stored = False
        if stored and _unstored.get(key) is caps:
            # A probe that wrote after this one keeps its answer, even when its own write failed.
            del _unstored[key]
        return stored


def reset_for_tests() -> None:
    _unstored.clear()


class StoredCapsReader:
    """``EndpointCapsReader`` over the probed endpoints: the most demanding Private mode any of them can serve."""

    def __init__(self, config_service: Any) -> None:  # noqa: ANN401 - the process's ConfigurationService
        self._store = CapsStore(config_service)

    async def _caps(self) -> list[EndpointCaps]:
        try:
            return [caps for caps in (await self._store.all()).values() if caps.n_ctx_per_slot is not None]
        except Exception:
            # Unknown capacity clamps nothing; the mode's own locality still holds.
            return []

    async def max_private_mode(self) -> AiMode | None:
        known = await self._caps()
        if not known:
            return None
        best: str = "cpu"
        for mode in _PRIVATE_ORDER:
            if any(caps.serves(mode) for caps in known):
                best = mode
        return cast("AiMode", best)

    async def card_availability(self) -> dict[AiMode, CardState]:
        known = await self._caps()
        states: dict[AiMode, CardState] = {"cloud": "unknown"}
        for mode in _PRIVATE_ORDER:
            state: CardState = "unknown" if not known else ("available" if any(c.serves(mode) for c in known) else "blocked")
            states[cast("AiMode", mode)] = state
        return states
