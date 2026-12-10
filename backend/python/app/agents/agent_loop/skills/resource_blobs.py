"""Where a skill's bundled files live: blob storage, one immutable document per file content.

The graph keeps only metadata (path, document id, size, sha256, content type; see
`graph_store.py`). A changed file is a new document, so every version of a skill keeps
reading the documents it named. Documents are purged only when the versions that name
them are erased.

One `SkillResourceBlobs` per process, set at start-up (`configure_skill_resource_blobs`)
by each service that reads or writes skills: the stores are built in many places that
hold only the graph.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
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
            # Named here: the caller's error says only that a file is damaged, and it must be found to be fixed.
            logger.warning("skill file document %s of org %s is gone from storage", document_id, org_id)
            raise SkillResourcesDamaged("a skill file is gone from storage") from exc
        except Exception as exc:
            raise SkillResourcesUnavailable("a skill file could not be read from storage") from exc

    async def purge(self, org_id: str, document_id: str) -> None:
        await self._blobs.purge_document(org_id, document_id)


_blobs: SkillResourceBlobs | None = None


def configure_skill_resource_blobs(blobs: SkillResourceBlobs | None) -> None:
    global _blobs  # noqa: PLW0603 - one store per process, set once at start-up
    _blobs = blobs


def skill_resource_blobs() -> SkillResourceBlobs:
    if _blobs is None:
        raise SkillResourcesUnavailable("skill file storage is not configured in this service")
    return _blobs


async def fetch_many(org_id: str, document_ids: Mapping[str, str]) -> dict[str, bytes]:
    """``{path: document_id}`` -> ``{path: bytes}``, a few reads at a time."""
    if not document_ids:
        return {}
    blobs = skill_resource_blobs()
    gate = asyncio.Semaphore(_FETCH_CONCURRENCY)

    async def one(document_id: str) -> bytes:
        async with gate:
            return await blobs.get(org_id, document_id)

    paths = list(document_ids)
    contents = await asyncio.gather(*(one(document_ids[p]) for p in paths))
    return dict(zip(paths, contents, strict=True))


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
