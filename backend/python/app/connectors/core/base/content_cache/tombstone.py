"""Delete marks on the shared cache volume.

A delete leaves a tombstone beside the connector's dir. A fetch on another replica sees it with one ``stat`` per
watchdog tick and then confirms it against the connector's app status, because a tombstone only counts while the
connector is DELETING or gone (a reverted delete whose mark could not be removed must not stop a live connector).
Nothing here raises for a missing, full or unreachable cache: the delete never fails on the cache.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from app.connectors.core.base.content_cache import layout

if TYPE_CHECKING:
    from collections.abc import Mapping

CACHE_DIR_ENV = "PIPESHUB_CONNECTOR_CACHE_DIR"
SCRATCH_ENV = "PIPESHUB_CONNECTOR_SCRATCH_DIR"


def default_cache_root() -> Path:
    raw = os.environ.get(CACHE_DIR_ENV, "").strip()
    return Path(raw) if raw else Path(os.path.expanduser("~")) / "pipeshub-connector-cache"


def default_scratch_root(environ: Mapping[str, str] = os.environ) -> Path:
    """Where a sync keeps its index. Without a configured directory a private (0700) child of the temp directory: the temp directory
    itself is shared (mode 1777), and ``RepoIndex`` refuses a directory other users can reach."""
    return Path(environ.get(SCRATCH_ENV) or (Path(tempfile.gettempdir()) / f"pipeshub-git-scratch-{os.getuid()}"))


class Tombstones:
    """Implements ``ConnectorCacheMarks`` (``event_service``) and the watchdog's tombstone check."""

    def __init__(self, cache: Path) -> None:
        self.cache = cache

    def write(self, org_id: str, connector_id: str) -> bool:
        """Atomically create the mark. False when it could not be written (full disk, bad id, no volume)."""
        try:
            path = layout.tombstone(self.cache, org_id, connector_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_bytes(b"")
                os.replace(tmp, path)
            finally:
                with contextlib.suppress(OSError):
                    tmp.unlink()
            return True
        except (OSError, ValueError):
            return False

    def exists(self, org_id: str, connector_id: str) -> bool:
        """One ``stat``. An answer that is not a clear yes is no: the status check is the other signal."""
        try:
            return layout.tombstone(self.cache, org_id, connector_id).exists()
        except (OSError, ValueError):
            return False

    def age_s(self, org_id: str, connector_id: str, now: float) -> float | None:
        try:
            return now - layout.tombstone(self.cache, org_id, connector_id).stat().st_mtime
        except (OSError, ValueError):
            return None

    def remove(self, org_id: str, connector_id: str) -> bool:
        try:
            layout.tombstone(self.cache, org_id, connector_id).unlink(missing_ok=True)
            return True
        except (OSError, ValueError):
            return False

    def listed(self) -> list[tuple[str, str]]:
        """Every ``(org, connector)`` with a mark."""
        found: list[tuple[str, str]] = []
        try:
            orgs = list(os.scandir(self.cache))
        except OSError:
            return found
        for org in orgs:
            marks = Path(org.path) / layout.TOMBSTONE_DIR
            try:
                found += [(org.name, e.name) for e in os.scandir(marks) if not e.name.startswith(".")]
            except OSError:
                continue
        return found

    async def write_delete_marks(self, org_id: str, connector_id: str) -> None:
        if not await asyncio.to_thread(self.cache.is_dir):
            return  # no cache on this volume (git mode never ran here, or the home is read-only): nothing fetches, nothing to stop
        if not await asyncio.to_thread(self.write, org_id, connector_id):
            raise OSError("tombstone not written")

    async def clear_delete_marks(self, org_id: str, connector_id: str) -> None:
        await asyncio.to_thread(self.remove, org_id, connector_id)

    async def remove_deleted(self, org_id: str, connector_id: str) -> None:
        # Deferred: the sweeper imports this module.
        from app.connectors.core.base.content_cache.sweeper import Sweeper

        if await asyncio.to_thread(Sweeper(self.cache).remove_deleted, org_id, connector_id):
            await self.clear_delete_marks(org_id, connector_id)  # last: until the files are gone it tells a fetch to stop
