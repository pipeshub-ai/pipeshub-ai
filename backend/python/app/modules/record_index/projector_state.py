"""What the record-index projector remembers between runs, in the config store through ``ConfigurationService``.

Per ``(org, connector, index store)``: the feed watermark, the full pass's checkpoint, the projection epoch the connector
was last fully projected at, and the key epochs it last projected with. Per ``(org, index store)``: the deletion log's
watermark and the purges whose second pass is due. Per org: the projection epoch.

Per org, also the deletion log's trim horizon (``deletionLogTrimmedBefore``): the trimmer raises it before it removes
a row, so a reader whose checkpoint is below it knows rows it never read are gone.

Every key sits under ``PROJECTOR_ROOT/<org>/``, so the org's erase removes them with it.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any, Protocol

from app.config.configuration_service import delete_config_confirmed
from app.modules.record_index.stores import StoreWriteFailed

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

PROJECTOR_ROOT = "/services/recordIndex/projector"
MAX_CAS_RETRIES = 5


def trim_horizon_key(org_id: str) -> str:
    return f"{PROJECTOR_ROOT}/{org_id}/deletionLogTrimmedBefore"


def _horizon_of(raw: object) -> int:
    value = raw.get("before_ms") if isinstance(raw, dict) else None
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


async def raise_trim_horizon(config: ConfigurationService, org_id: str, before_ms: int) -> None:
    """Raise the org's trim horizon to ``before_ms`` by compare-and-set, never lower. Raises when it is not stored: the
    trimmer then removes nothing, so no row goes unannounced."""
    key = trim_horizon_key(org_id)
    for _ in range(MAX_CAS_RETRIES):
        raw = await config.get_config(key, use_cache=False, raise_on_error=True)
        if _horizon_of(raw) >= before_ms:
            return
        if await config.compare_and_set_config(key, raw, {"before_ms": int(before_ms)}):
            return
    raise StoreWriteFailed("deletion log trim horizon lost every compare-and-set round")


class ProjectorState(Protocol):
    async def load(self, org_id: str, connector_id: str, store: str) -> dict[str, Any] | None: ...

    async def save(self, org_id: str, connector_id: str, store: str, state: dict[str, Any]) -> None: ...

    async def clear(self, org_id: str, connector_id: str, store: str) -> None: ...

    async def load_deletions(self, org_id: str, store: str) -> dict[str, Any] | None: ...

    async def save_deletions(self, org_id: str, store: str, state: dict[str, Any]) -> None: ...

    async def proj_epoch(self, org_id: str) -> int: ...

    async def bump_proj_epoch(self, org_id: str) -> int: ...

    async def trim_horizon(self, org_id: str) -> int: ...


def _slug(connector_id: str) -> str:
    return hashlib.sha256(connector_id.encode()).hexdigest()[:32]


class ConfigProjectorState:
    def __init__(self, config: ConfigurationService) -> None:
        self._config = config

    @staticmethod
    def _connector_key(org_id: str, connector_id: str, store: str) -> str:
        return f"{PROJECTOR_ROOT}/{org_id}/connectors/{store}/{_slug(connector_id)}"

    @staticmethod
    def _deletions_key(org_id: str, store: str) -> str:
        return f"{PROJECTOR_ROOT}/{org_id}/deletions/{store}"

    @staticmethod
    def _epoch_key(org_id: str) -> str:
        return f"{PROJECTOR_ROOT}/{org_id}/projEpoch"

    async def _get(self, key: str) -> dict[str, Any] | None:
        # A failed read raises: read as "no state", a connector would be projected again from the start, and a lost
        # deletion watermark would replay the whole log.
        raw = await self._config.get_config(key, use_cache=False, raise_on_error=True)
        return raw if isinstance(raw, dict) else None

    async def _set(self, key: str, value: dict[str, Any]) -> None:
        try:
            saved = await self._config.update_config(key, lambda _current: value)
        except ConnectionError as e:  # the store refused the write, as a False from it did
            raise StoreWriteFailed("record index projector state was not saved") from e
        if not saved:
            raise StoreWriteFailed("record index projector state was not saved")

    async def load(self, org_id: str, connector_id: str, store: str) -> dict[str, Any] | None:
        return await self._get(self._connector_key(org_id, connector_id, store))

    async def save(self, org_id: str, connector_id: str, store: str, state: dict[str, Any]) -> None:
        await self._set(self._connector_key(org_id, connector_id, store), state)

    async def clear(self, org_id: str, connector_id: str, store: str) -> None:
        if not await delete_config_confirmed(self._config, self._connector_key(org_id, connector_id, store)):
            raise StoreWriteFailed("record index projector state was not removed")

    async def load_deletions(self, org_id: str, store: str) -> dict[str, Any] | None:
        return await self._get(self._deletions_key(org_id, store))

    async def save_deletions(self, org_id: str, store: str, state: dict[str, Any]) -> None:
        await self._set(self._deletions_key(org_id, store), state)

    async def proj_epoch(self, org_id: str) -> int:
        held = await self._get(self._epoch_key(org_id))
        return int(held.get("epoch", 0)) if held else 0

    async def bump_proj_epoch(self, org_id: str) -> int:
        key = self._epoch_key(org_id)
        for _ in range(MAX_CAS_RETRIES):
            raw = await self._config.get_config(key, use_cache=False, raise_on_error=True)
            held = raw if isinstance(raw, dict) else None
            epoch = int(held.get("epoch", 0)) + 1 if held else 1
            if await self._config.compare_and_set_config(key, held, {"epoch": epoch}):
                return epoch
        raise StoreWriteFailed("projection epoch lost every compare-and-set round")

    async def trim_horizon(self, org_id: str) -> int:
        return _horizon_of(await self._config.get_config(trim_horizon_key(org_id), use_cache=False, raise_on_error=True))


class InMemoryProjectorState:
    def __init__(self) -> None:
        self.connectors: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.deletions: dict[tuple[str, str], dict[str, Any]] = {}
        self.epochs: dict[str, int] = {}
        self.trimmed_before: dict[str, int] = {}

    async def load(self, org_id: str, connector_id: str, store: str) -> dict[str, Any] | None:
        held = self.connectors.get((org_id, connector_id, store))
        return dict(held) if held is not None else None

    async def save(self, org_id: str, connector_id: str, store: str, state: dict[str, Any]) -> None:
        self.connectors[(org_id, connector_id, store)] = dict(state)

    async def clear(self, org_id: str, connector_id: str, store: str) -> None:
        self.connectors.pop((org_id, connector_id, store), None)

    async def load_deletions(self, org_id: str, store: str) -> dict[str, Any] | None:
        held = self.deletions.get((org_id, store))
        return dict(held) if held is not None else None

    async def save_deletions(self, org_id: str, store: str, state: dict[str, Any]) -> None:
        self.deletions[(org_id, store)] = dict(state)

    async def proj_epoch(self, org_id: str) -> int:
        return self.epochs.get(org_id, 0)

    async def bump_proj_epoch(self, org_id: str) -> int:
        self.epochs[org_id] = self.epochs.get(org_id, 0) + 1
        return self.epochs[org_id]

    async def trim_horizon(self, org_id: str) -> int:
        return self.trimmed_before.get(org_id, 0)
