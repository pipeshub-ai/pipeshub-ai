"""Projection watermarks: per partition, the authority ``seq`` the index holds every change up to, and under what.

A watermark is valid only under the collection's current epoch (``CollectionEpochs``: a drop or an install-wide model
change moves it) and the org's current generation (an org-scoped model change bumps it before and after its deletes,
``bump_generation``): a pass that began before the last bump is refused at commit, and any mark it got through is of a
generation no read accepts, so the partition reads as rebuilding until it is reconciled.

Writes are compare-and-set (``ConfigurationService.compare_and_set_config``): two overlapping passes can never move a
watermark back, and an incremental pass keeps the time of the last full pass (``full_at_ms``), which schedules the next.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.config.configuration_service import delete_config_or_raise

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.modules.memory_index.items import PartitionKey

WATERMARK_DIRECTORY = "/services/memory_index/watermark/"  # <org>/<collection>/...
_CAS_ATTEMPTS = 8


@dataclass(frozen=True)
class Watermark:
    epoch: str
    seq: int
    at_ms: int
    generation: int = 0
    full_at_ms: int = 0


class ProjectionWatermarks:
    def __init__(self, config_service: ConfigurationService) -> None:
        self._config = config_service

    @staticmethod
    def key(collection: str, org_id: str, partition: PartitionKey) -> str:
        # The org first: the org erase removes everything under ``<directory><org>/`` (``org_purge.org_keyed_directories``).
        return f"{WATERMARK_DIRECTORY}{org_id}/{collection}/p/{partition.kind}/{partition.owner_id}"

    @staticmethod
    def _generation_key(collection: str, org_id: str) -> str:
        return f"{WATERMARK_DIRECTORY}{org_id}/{collection}/generation"

    async def _read(self, key: str) -> object:
        return await self._config.get_config(key, use_cache=False, raise_on_error=True)

    async def get(self, collection: str, org_id: str, partition: PartitionKey) -> Watermark | None:
        return _parse(await self._read(self.key(collection, org_id, partition)))

    async def generation(self, collection: str, org_id: str) -> int:
        raw = await self._read(self._generation_key(collection, org_id))
        return raw.get("n", 0) if isinstance(raw, dict) and isinstance(raw.get("n"), int) else 0

    async def bump_generation(self, collection: str, org_id: str) -> int:
        key = self._generation_key(collection, org_id)
        for _ in range(_CAS_ATTEMPTS):
            raw = await self._read(key)
            current = raw.get("n", 0) if isinstance(raw, dict) and isinstance(raw.get("n"), int) else 0
            if await self._config.compare_and_set_config(key, raw if raw is not None else None, {"n": current + 1}):
                return current + 1
        raise RuntimeError("the memory index generation could not be moved")

    async def advance(self, collection: str, org_id: str, partition: PartitionKey, mark: Watermark, *, full: bool) -> bool:
        """Store ``mark`` unless a stored watermark of the same epoch and generation is already further; never backwards.
        False, storing nothing, when the org's generation is no longer the mark's (a reset since the pass began)."""
        key = self.key(collection, org_id, partition)
        for _ in range(_CAS_ATTEMPTS):
            if await self.generation(collection, org_id) != mark.generation:
                return False
            raw = await self._read(key)
            stored = _parse(raw)
            same = stored is not None and (stored.epoch, stored.generation) == (mark.epoch, mark.generation)
            seq = max(mark.seq, stored.seq) if same else mark.seq
            full_at = mark.at_ms if full else (stored.full_at_ms if same else 0)
            value = {"epoch": mark.epoch, "seq": seq, "at": mark.at_ms, "gen": mark.generation, "full": full_at}
            if await self._config.compare_and_set_config(key, raw if raw is not None else None, value):
                return True
        raise RuntimeError("the projection watermark could not be written")

    async def forget(self, collection: str, org_id: str, partition: PartitionKey) -> None:
        # Raises when the key may still be stored: a watermark left behind would vouch for points that are gone.
        await delete_config_or_raise(self._config, self.key(collection, org_id, partition))


def _parse(raw: object) -> Watermark | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("epoch"), str) or not isinstance(raw.get("seq"), int):
        return None
    return Watermark(raw["epoch"], raw["seq"], int(raw.get("at", 0)), int(raw.get("gen", 0)), int(raw.get("full", 0)))
