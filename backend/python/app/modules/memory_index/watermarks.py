"""Projection watermarks: per partition, the authority ``seq`` the index holds every change up to, and under which epoch.

The epoch is the collection's (``CollectionEpochs``): a drop or a model-change rebuild moves it, which makes every
watermark written under the old one stale, so the partition reads as rebuilding until it is reconciled again.

Python's KV has no compare-and-set (root AGENTS.md): two projectors can race on one key. Each writes the ``seq`` it read
before it projected, so a lost race leaves the lower one, which only makes a read report ``index_lagging`` until the next
pass; it never claims a change that is not in the index.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.modules.memory_index.items import PartitionKey

WATERMARK_DIRECTORY = "/services/memory_index/watermark/"  # <org>/<collection>/<kind>/<owner id>


@dataclass(frozen=True)
class Watermark:
    epoch: str
    seq: int
    at_ms: int


class ProjectionWatermarks:
    def __init__(self, config_service: ConfigurationService) -> None:
        self._config = config_service

    @staticmethod
    def key(collection: str, org_id: str, partition: PartitionKey) -> str:
        # The org first: the org erase removes everything under ``<directory>/<org>/`` (``org_purge.org_keyed_directories``).
        return f"{WATERMARK_DIRECTORY}{org_id}/{collection}/{partition.kind}/{partition.owner_id}"

    async def get(self, collection: str, org_id: str, partition: PartitionKey) -> Watermark | None:
        raw = await self._config.get_config(self.key(collection, org_id, partition), use_cache=False, raise_on_error=True)
        if not isinstance(raw, dict) or not isinstance(raw.get("epoch"), str) or not isinstance(raw.get("seq"), int):
            return None
        return Watermark(raw["epoch"], raw["seq"], int(raw.get("at", 0)))

    async def put(self, collection: str, org_id: str, partition: PartitionKey, mark: Watermark) -> None:
        value = {"epoch": mark.epoch, "seq": mark.seq, "at": mark.at_ms}
        if not await self._config.set_config(self.key(collection, org_id, partition), value, keep_in_cache=False):
            raise RuntimeError("the projection watermark could not be written")

    async def forget(self, collection: str, org_id: str, partition: PartitionKey) -> None:
        await self._config.delete_config(self.key(collection, org_id, partition))
