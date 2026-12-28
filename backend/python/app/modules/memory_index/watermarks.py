"""Projection watermarks: per partition, the authority ``seq`` the index holds every change up to, and under what.

A watermark is valid only under the collection's current epoch (``CollectionEpochs``: a drop or an install-wide model
change moves it) and the org's current generation. An org-scoped model change moves the generation and marks it in progress
before its deletes (``begin_reset``) and moves it again when they are done (``finish_reset``): while a reset is in progress
no commit is accepted and no read is complete, and a mark of an older generation is refused at commit and rejected on read,
so the partition reads as rebuilding until it is reconciled. A failed delete still finishes the reset, so the reconciler
can refill; only a ``finish_reset`` that itself fails leaves the org in progress until the reset is retried.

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
    model: str = ""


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

    async def generation_state(self, collection: str, org_id: str) -> tuple[int, bool]:
        """The org's generation, and whether a reset is in progress (begun and not finished: nothing may be certified)."""
        raw = await self._read(self._generation_key(collection, org_id))
        if not isinstance(raw, dict):
            return 0, False
        n = raw.get("n", 0) if isinstance(raw.get("n"), int) else 0
        return n, raw.get("resetting") is True

    async def orgs(self) -> set[str]:
        """Every org a watermark is held for: the orgs whose index may hold points, whatever the parts registry still holds.
        An outage raises (``ConfigStoreUnavailable``), never an empty set."""
        # shortcut: lists one key per partition of every org each round; keep an org-level key if the listing gets slow.
        keys = await self._config.list_keys_in_directory(WATERMARK_DIRECTORY)
        return {org for key in keys if key.startswith(WATERMARK_DIRECTORY)
                for org in [key[len(WATERMARK_DIRECTORY):].split("/", 1)[0]] if org}

    async def generation(self, collection: str, org_id: str) -> int:
        return (await self.generation_state(collection, org_id))[0]

    async def begin_reset(self, collection: str, org_id: str) -> int:
        """A new generation, marked in progress until ``finish_reset``: a reset that cannot finish leaves the org uncertifiable."""
        return await self._move_generation(collection, org_id, resetting=True)

    async def finish_reset(self, collection: str, org_id: str) -> int:
        return await self._move_generation(collection, org_id, resetting=False)

    async def _move_generation(self, collection: str, org_id: str, *, resetting: bool) -> int:
        key = self._generation_key(collection, org_id)
        for _ in range(_CAS_ATTEMPTS):
            raw = await self._read(key)
            current = raw.get("n", 0) if isinstance(raw, dict) and isinstance(raw.get("n"), int) else 0
            if await self._config.compare_and_set_config(key, raw if raw is not None else None, {"n": current + 1, "resetting": resetting}):
                return current + 1
        raise RuntimeError("the memory index generation could not be moved")

    async def advance(self, collection: str, org_id: str, partition: PartitionKey, mark: Watermark, *, full: bool) -> bool:
        """Store ``mark`` unless a stored watermark of the same epoch and generation is already further; never backwards.
        False, storing nothing, when the org's generation is no longer the mark's (a reset since the pass began)."""
        key = self.key(collection, org_id, partition)
        for _ in range(_CAS_ATTEMPTS):
            generation, resetting = await self.generation_state(collection, org_id)
            if resetting or generation != mark.generation:
                return False
            raw = await self._read(key)
            stored = _parse(raw)
            same = stored is not None and (stored.epoch, stored.generation, stored.model) == (mark.epoch, mark.generation, mark.model)
            seq = max(mark.seq, stored.seq) if same else mark.seq
            full_at = mark.at_ms if full else (stored.full_at_ms if same else 0)
            value: dict[str, object] = {"epoch": mark.epoch, "seq": seq, "at": mark.at_ms, "gen": mark.generation, "full": full_at}
            if mark.model:
                value["model"] = mark.model
            if await self._config.compare_and_set_config(key, raw if raw is not None else None, value):
                return True
        raise RuntimeError("the projection watermark could not be written")

    async def outdate(self, collection: str, org_id: str, partition: PartitionKey) -> None:
        """The partition's watermark vouches for nothing until a full pass, and keeps the org listed (``orgs``)."""
        key = self.key(collection, org_id, partition)
        for _ in range(_CAS_ATTEMPTS):
            if await self._config.compare_and_set_config(key, await self._read(key), {"epoch": "", "seq": 0}):
                return
        raise RuntimeError("the projection watermark could not be outdated")

    @staticmethod
    def _deleting_key(collection: str, org_id: str, partition: PartitionKey) -> str:
        return f"{WATERMARK_DIRECTORY}{org_id}/{collection}/deleting/{partition.kind}/{partition.owner_id}"

    async def deleting(self, collection: str, org_id: str, partition: PartitionKey) -> None:
        """A partition whose points are being deleted: it vouches for nothing, and keeps the org listed (``orgs``) until
        ``deleted``, so a delete that fails after the watermark went is retried by a later round."""
        await self._config.create_config_if_absent(self._deleting_key(collection, org_id, partition), {"deleting": True})

    async def deleted(self, collection: str, org_id: str, partition: PartitionKey) -> None:
        await delete_config_or_raise(self._config, self._deleting_key(collection, org_id, partition))

    async def forget(self, collection: str, org_id: str, partition: PartitionKey) -> None:
        # Raises when the key may still be stored: a watermark left behind would vouch for points that are gone.
        await delete_config_or_raise(self._config, self.key(collection, org_id, partition))


def _parse(raw: object) -> Watermark | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("epoch"), str) or not isinstance(raw.get("seq"), int):
        return None
    model = raw.get("model")
    return Watermark(
        raw["epoch"], raw["seq"], int(raw.get("at", 0)), int(raw.get("gen", 0)), int(raw.get("full", 0)),
        model if isinstance(model, str) else "",
    )
