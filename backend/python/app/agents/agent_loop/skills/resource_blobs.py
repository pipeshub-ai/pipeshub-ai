"""Where a skill's bundled files live: blob storage, one immutable document per file content.

The graph keeps only metadata (path, document id, size, sha256, content type; see
`graph_store.py`). A changed file is a new document, so every version of a skill keeps
reading the documents it named. Documents are purged only when the versions that name
them are erased. A stored file whose content a built-in pack ships is read from the pack instead (`bundled_files.py`),
so built-in skills do not depend on what storage holds (local storage keeps files on one replica's own disk).

One `SkillResourceBlobs` per process, set at start-up (`configure_skill_resource_blobs`)
by each service that reads or writes skills: the stores are built in many places that
hold only the graph.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
from contextvars import ContextVar
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    import logging
    from collections.abc import Iterable, Mapping

    from app.config.configuration_service import ConfigurationService

__all__ = [
    "TEXT_CONTENT_TYPE",
    "SkillResourceBlobs",
    "SkillResourcesDamaged",
    "SkillResourcesUnavailable",
    "StorageSkillResourceBlobs",
    "configure_skill_resource_blobs",
    "content_type_for",
    "fetch_many",
    "purge_many",
    "skill_files_refusal_text",
    "skill_resource_blobs",
]

logger = logging.getLogger(__name__)

# A resource written as text: read back as `str`. Anything else is read back as bytes.
TEXT_CONTENT_TYPE = "text/plain; charset=utf-8"
_FETCH_CONCURRENCY = 8
# Whether the files `fetch_many` reads are a seeded built-in's, for the not-found line (`StorageSkillResourceBlobs.get`).
_reading_builtin: ContextVar[bool] = ContextVar("skill_files_reading_builtin", default=False)


class SkillResourcesUnavailable(Exception):
    """Skill files could not be stored or read (storage unreachable, or not configured in this process)."""


class SkillResourcesDamaged(SkillResourcesUnavailable):
    """A skill file is gone from storage or no longer matches its stored hash: retrying cannot help, the file has to
    be uploaded again."""


def skill_files_refusal_text(name: str, exc: BaseException | None) -> str:
    """What the model is told when a skill's files can't be handed out."""
    if isinstance(exc, SkillResourcesDamaged):
        return (
            f"A file of skill {name!r} is missing or damaged in storage, so the skill's files can't be used. "
            "Retrying won't help: tell the user the skill's owner has to upload the file again."
        )
    return f"The files of skill {name!r} can't be read right now; try again shortly"


class SkillResourceBlobs(Protocol):
    async def put(self, org_id: str, skill_key: str, path: str, data: bytes, content_type: str) -> str:
        """Store ``data`` as a new document and return its id."""
        ...

    async def get(self, org_id: str, document_id: str) -> bytes: ...

    async def purge(self, org_id: str, document_id: str) -> None:
        """Remove the document; already gone is not an error."""
        ...


_OCTET_STREAM = "application/octet-stream"


def _registered_type(path: str) -> str | None:
    """The type the file-type registry (`app.config.file_types`) gives ``path``'s extension, or None. Read from the
    registry, never from the host's `mimetypes` tables: the type is part of what a stored file is, so it must not
    depend on where it was stored."""
    from app.config import file_types

    known = file_types.by_extension(posixpath.splitext(path)[1].lstrip(".").lower())
    return known.mimes[0] if known is not None and known.mimes else None


def is_binary_kind(path: str) -> bool:
    """Whether ``path`` names a kind of file that is binary by nature (a PDF, an Office Open XML file, an image other
    than SVG, a font): it is never stored as text, even when its bytes happen to decode as UTF-8."""
    mime = _registered_type(path) or ""
    return (
        mime == "application/pdf"
        or mime.startswith(("application/vnd.openxmlformats-officedocument.", "font/"))
        or (mime.startswith("image/") and mime != "image/svg+xml")
    )


def content_type_for(path: str, content: str | bytes) -> str:
    if isinstance(content, str):
        return TEXT_CONTENT_TYPE
    return _registered_type(path) or _OCTET_STREAM


class StorageSkillResourceBlobs:
    """`SkillResourceBlobs` over the storage service, through `BlobStorage` (local, S3 and Azure)."""

    def __init__(self, config_service: ConfigurationService, logger: logging.Logger) -> None:
        from app.modules.transformers.blob_storage import BlobStorage

        self._blobs = BlobStorage(logger, config_service)
        self._config_service = config_service

    async def put(self, org_id: str, skill_key: str, path: str, data: bytes, content_type: str) -> str:
        # Stored under a name of its own, not the skill's path: the storage service admits only the extensions it
        # knows (a `.toml`, `LICENSE` or `.xsd` would be refused), and the graph keeps the path and the type.
        text = content_type == TEXT_CONTENT_TYPE
        extension = "txt" if text else "bin"
        document_id, _size = await self._blobs.save_binary_to_storage(
            org_id, skill_key, f"resource.{extension}", extension, "text/plain" if text else _OCTET_STREAM, data,
            document_path=f"skills/{skill_key}",
        )
        if not document_id:
            raise SkillResourcesUnavailable("the storage service did not store a skill file")
        return document_id

    async def get(self, org_id: str, document_id: str) -> bytes:
        from app.modules.transformers.blob_storage import StorageDocumentNotFoundError

        try:
            return await self._blobs.read_binary_from_storage(org_id, document_id)
        except StorageDocumentNotFoundError as exc:
            # Named here: the caller's error says only that a file is damaged, and it must be found to be fixed. On
            # local storage the usual cause is the disk itself: another replica stored the file, or the disk was not
            # kept across a restart. The line says so; the fix is shared storage (S3, Azure) or one replica on a
            # persistent volume, then uploading the file again.
            storage_type = await self._storage_type()
            logger.warning(
                "skill_file.gone_from_storage",
                extra={
                    # org_id comes from the bound org context: the logger never takes it from `extra`.
                    "document_id": document_id, "storage_type": storage_type,
                    "likely_cause": "local_storage_not_shared_or_not_persistent" if storage_type == "local" else None,
                    # A built-in's file is served from its pack unless an older pack shipped it (an org edited the
                    # built-in before an upgrade): then resetting the built-in brings the current files back.
                    "builtin": _reading_builtin.get(),
                },
            )
            raise SkillResourcesDamaged("a skill file is gone from storage") from exc
        except Exception as exc:
            raise SkillResourcesUnavailable("a skill file could not be read from storage") from exc

    async def purge(self, org_id: str, document_id: str) -> None:
        await self._blobs.purge_document(org_id, document_id)

    async def _storage_type(self) -> str | None:
        """The configured storage type, for the not-found line only: None when the setting can't be read."""
        from app.config.constants.service import config_node_constants

        try:
            # `raise_on_error`: without it a store that cannot be read answers None, as an unset key does, and an
            # outage on S3 or Azure would be logged as local storage. `get_config` has already logged the failure.
            storage = await self._config_service.get_config(
                config_node_constants.STORAGE.value, use_cache=True, raise_on_error=True,
            )
        except Exception:
            return None
        # A setting that was read and has no type means local, as the Node storage service reads it.
        value = storage.get("storageType") if isinstance(storage, dict) else None
        return value if isinstance(value, str) and value else "local"


_blobs: SkillResourceBlobs | None = None


def configure_skill_resource_blobs(blobs: SkillResourceBlobs | None) -> None:
    global _blobs  # noqa: PLW0603 - one store per process, set once at start-up
    _blobs = blobs


def skill_resource_blobs() -> SkillResourceBlobs:
    if _blobs is None:
        raise SkillResourcesUnavailable("skill file storage is not configured in this service")
    return _blobs


async def fetch_many(
    org_id: str, document_ids: Mapping[str, str], digests: Mapping[str, str] | None = None, *, builtin: bool = False,
) -> dict[str, bytes]:
    """``{path: document_id}`` -> ``{path: bytes}``, a few reads at a time. A path whose ``digests`` entry (the sha256
    stored for it) is the digest of a file a built-in pack ships is served from the pack, not from storage
    (`bundled_files`): a built-in skill then works whatever blob storage holds. Callers still check every file
    against its stored hash. ``builtin`` says the files are a seeded built-in's, for the not-found line."""
    if not document_ids:
        return {}
    from app.agents.agent_loop.skills.bundled_files import bundled_files

    shipped = await bundled_files() if digests else {}
    found = {p: shipped[d] for p in document_ids if (d := (digests or {}).get(p)) is not None and d in shipped}
    paths = [p for p in document_ids if p not in found]
    if not paths:
        return found
    blobs = skill_resource_blobs()
    gate = asyncio.Semaphore(_FETCH_CONCURRENCY)

    async def one(document_id: str) -> bytes:
        async with gate:
            return await blobs.get(org_id, document_id)

    token = _reading_builtin.set(builtin)  # the reads below run in tasks, which copy it
    try:
        contents = await asyncio.gather(*(one(document_ids[p]) for p in paths))
    finally:
        _reading_builtin.reset(token)
    return {**found, **dict(zip(paths, contents, strict=True))}


async def purge_many(org_id: str, document_ids: Iterable[str]) -> None:
    """Purge every document; raises after trying them all if any purge failed, so the caller keeps its records
    and can run again."""
    ids = list(dict.fromkeys(d for d in document_ids if d))
    if not ids:
        return
    blobs = skill_resource_blobs()
    failed = 0
    for document_id in ids:
        try:
            await blobs.purge(org_id, document_id)
        except Exception:
            failed += 1
    if failed:
        raise SkillResourcesUnavailable(f"{failed} skill file(s) could not be purged from storage")
