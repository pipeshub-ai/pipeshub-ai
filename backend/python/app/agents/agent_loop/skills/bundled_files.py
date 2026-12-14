"""The files the built-in skill packs ship with this build, by sha256.

A seeded built-in keeps its files in blob storage like any other skill, but a read of a file whose stored sha256 is
the digest of a shipped pack file is served from the pack (`resource_blobs.fetch_many`). The bytes are the same (the
hash says so), and the pack is in every process of every replica. So built-in skills keep working when blob storage
does not hold their files: local storage on a replica that did not seed them, or lost with the disk of a replica that
did (no persistent volume, a restart, a rollout).

Files are matched by content, not by skill: a member's copy of a pack file is served the same way, and a file the
current packs no longer ship is read from storage as before.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

__all__ = ["bundled_files", "read_pack_files"]

logger = logging.getLogger(__name__)

_BUILTIN_PACKS_ROOT = Path(__file__).with_name("builtin_packs")

_index: dict[str, bytes] | None = None
_load_lock = threading.Lock()


def read_pack_files(roots: Iterable[str]) -> dict[str, bytes]:
    """``{sha256: bytes}`` of every file the seeder stores for the packs under ``roots``: the resources of each skill
    ``load_skills_from_dir`` finds there, as ``discover_resources`` lists them, so the index and the stored files are
    one set. A file that cannot be read is left out: it is then read from storage."""
    from app.agent_loop_lib.modules.providers.skills.loader import (
        load_skills_from_dir,
    )

    files: dict[str, bytes] = {}
    unreadable = 0
    for root in roots:
        for skill in load_skills_from_dir(root):
            if not skill.root_dir:
                continue
            for paths in skill.resources.values():
                for relative in paths:
                    try:
                        with open(os.path.join(skill.root_dir, relative), "rb") as f:
                            data = f.read()
                    except OSError:
                        unreadable += 1
                        continue
                    files[hashlib.sha256(data).hexdigest()] = data
    if unreadable:
        logger.warning("skill_packs.files_unreadable", extra={"file_count": unreadable})
    return files


def _load() -> dict[str, bytes]:
    global _index  # noqa: PLW0603 - read once per process: the packs are part of the build
    with _load_lock:
        if _index is None:
            try:
                from app.agents.agent_loop.skills.builtin_seeder import (
                    builtin_pack_roots,
                )

                _index = read_pack_files(builtin_pack_roots(str(_BUILTIN_PACKS_ROOT)))
            except Exception as exc:
                # The index only spares storage reads: without it every file is read from storage, as before it.
                from app.utils import error_class

                error_class.log_failure(logger, "skill_packs.index_unavailable", exc, include_error_text=False)
                _index = {}
        return _index


async def bundled_files() -> Mapping[str, bytes]:
    """The shipped pack files by sha256; read from disk on first use, off the event loop."""
    index = _index
    return index if index is not None else await asyncio.to_thread(_load)
