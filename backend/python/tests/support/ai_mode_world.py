"""A configuration service the AI-mode resolver can read, with a settable mode and endpoint answers."""

from __future__ import annotations

import time
from typing import Any

from tests.support.config_double import bridge_cas_class

AI_MODELS = "/services/aiModels"
PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy")


def clear_proxy_env(monkeypatch: Any) -> None:  # noqa: ANN401 - pytest.MonkeyPatch
    """An inherited proxy would get the requests meant for the transport a test swaps in: httpx picks a proxy mount
    before the client's own transport."""
    for name in PROXY_ENV:
        monkeypatch.delenv(name, raising=False)


def without_deployment_secret(monkeypatch: Any) -> None:  # noqa: ANN401 - a pytest MonkeyPatch
    """Remove the deployment's ``SECRET_KEY`` however it was given: by value or by file (``SECRET_KEY_FILE``)."""
    from app.utils.encryption.secret_key_ring import FILE_SUFFIX, SECRET_KEY_ENV

    monkeypatch.delenv(SECRET_KEY_ENV, raising=False)
    monkeypatch.delenv(f"{SECRET_KEY_ENV}{FILE_SUFFIX}", raising=False)


class ModeConfig:
    def __init__(self, mode: str | None = None, ai_models: dict[str, Any] | None = None) -> None:
        self.values: dict[str, Any] = {AI_MODELS: dict(ai_models or {})}
        if mode is not None:
            self.set_mode(mode)
        self.listeners: list[Any] = []
        self.fail_reads = False
        self.reads = 0
        self.read_at: dict[str, float] = {}

    def set_mode(self, mode: str | None) -> None:
        document = dict(self.values.get(AI_MODELS) or {})
        if mode is None:
            document.pop("aiMode", None)
        else:
            document["aiMode"] = {"mode": mode}
        self.values[AI_MODELS] = document
        for listener in getattr(self, "listeners", []):
            listener(AI_MODELS)

    def add_change_listener(self, listener: Any) -> None:  # noqa: ANN401
        self.listeners.append(listener)

    def change_feed_seen_at(self) -> float:
        return time.monotonic()

    async def publish_change_heartbeat(self) -> None:
        return None

    async def get_config(self, key: str, default: Any = None, **kwargs: Any) -> Any:  # noqa: ANN401
        self.reads += 1
        if self.fail_reads:
            if kwargs.get("raise_on_error"):
                raise ConnectionError("store down")
            return default
        self.read_at[key] = time.monotonic()  # nothing is cached: every read is a fresh one
        return self.values.get(key, default)

    def cached_at(self, key: str) -> float | None:
        return self.read_at.get(key)

    async def set_config(self, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        self.values[key] = value
        for listener in self.listeners:
            listener(key)
        return True

    async def update_config(self, key: str, mutate: Any, *, default: Any = None, **kwargs: Any) -> bool:  # noqa: ANN401
        # edition.save_config_record replaces a record through update_config; it goes through set_config here, with the
        # caller's options, so a test that refuses or watches set_config sees the save too.
        from app.config.configuration_service import NO_CHANGE

        current = self.values.get(key)
        changed = mutate(default if current is None else current)
        return True if changed is NO_CHANGE else await self.set_config(key, changed, **kwargs)


bridge_cas_class(ModeConfig)


