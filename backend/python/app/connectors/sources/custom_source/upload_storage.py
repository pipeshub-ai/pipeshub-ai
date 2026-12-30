"""The connectors service's side of the storage service's upload routes.

A signed link is a credential: nothing here logs one, or keeps one.
"""

from __future__ import annotations

import hashlib
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from yarl import URL

from app.services.storage_documents import StorageDocuments, StorageUploadError
from app.utils.http_client_events import aiohttp_tracing
from app.utils.jwt import generate_jwt
from app.utils.request_context import inject_request_headers

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

_ROUTES = "/api/v1/document/internal/ingest-uploads"
#: The storage service's own address for links to a file it keeps on its disk.
_LOCAL_LINK_PATH = "/api/v1/document/ingest-uploads/local"
_TIMEOUT_SECONDS = 30.0
#: Answers that say "later": busy, down, or the same copy still being made.
_LATER = frozenset({409, 429, 500, 502, 503, 504})
#: The storage in use lacks what checking and keeping an upload needs: no file, text or blocks can be stored.
CANNOT_STORE = 501
CANNOT_STORE_MESSAGE = (
    "The file storage of this installation cannot keep the content of a custom source. "
    "Ask an administrator to use S3, Azure Blob Storage or the local disk as file storage."
)
#: How long an answer about the storage in use is kept: a changed setting is seen after that.
_KNOWN_SECONDS = 60


class StorageBusy(Exception):
    """Ask again later. ``status`` is None when no answer came."""

    def __init__(self, status: int | None) -> None:
        super().__init__(f"the storage service cannot answer now ({status or 'no answer'})")
        self.status = status


class StorageRejected(Exception):
    """A refusal that asking again will not change."""

    def __init__(self, status: int) -> None:
        super().__init__(f"the storage service answered {status}")
        self.status = status


class StorageElsewhere(StorageRejected):
    """The file is on another storage than the one in use, so it was not deleted."""

    def __init__(self) -> None:
        super().__init__(410)


def _answered(status: int) -> None:
    if status in _LATER:
        raise StorageBusy(status)
    if status >= 300:
        raise StorageRejected(status)


class UploadStorage:
    def __init__(self, config_service: ConfigurationService, logger: Any) -> None:  # noqa: ANN401
        self._config = config_service
        self._documents = StorageDocuments(config_service, logger)
        self._stores: dict[str, tuple[bool, float]] = {}

    async def upload_limit(self) -> int:
        return await self._documents.upload_limit()

    async def sign(self, org_id: str, **body: object) -> dict[str, Any]:
        """``connectorId``, ``uploadId``, ``extension``, ``size``, ``sha256``: a link to send the file to."""
        return await self._post(org_id, "sign", body)

    async def can_store(self, org_id: str) -> bool:
        """``False`` only when the storage in use says that it cannot keep an upload. Signing a link stores nothing.
        When it cannot be asked now the answer is ``True``, and what follows meets the same trouble and says so."""
        known = self._stores.get(org_id)
        if known and time.monotonic() - known[1] < _KNOWN_SECONDS:
            return known[0]
        try:
            await self.sign(
                org_id, connectorId="capability-probe", uploadId="capability-probe", extension="txt", size=1,
                sha256=hashlib.sha256(b"x").hexdigest(),
            )
            stores = True
        except StorageRejected as error:
            stores = error.status != CANNOT_STORE
        except (StorageBusy, StorageUploadError):
            return True
        if len(self._stores) >= 1_000:
            self._stores.clear()
        self._stores[org_id] = (stores, time.monotonic())
        return stores

    async def finish(self, org_id: str, *, timeout: float, **body: object) -> dict[str, Any]:
        """``sign``'s fields and ``copyId``: ``status`` ready with ``documentId``, or why the file was refused."""
        return await self._post(org_id, "complete", body, timeout=timeout)

    async def delete(self, org_id: str, **body: object) -> None:
        """``connectorId``, ``uploadId``: the file that was sent; with ``copyId``, the checked copy and its
        document. Returns once it is gone, or was never there."""
        if (await self._post(org_id, "delete", body)).get("deleted") is False:
            raise StorageElsewhere

    async def put(self, link: dict[str, Any], data: bytes) -> None:
        """Send bytes this service holds to a link ``sign`` gave."""
        url = link["url"]
        parts = urlsplit(url)
        if parts.path.endswith(_LOCAL_LINK_PATH):
            # The link names the address clients use. This service reaches storage at its own.
            base = urlsplit(await self._documents._storage_url())
            url = urlunsplit((base.scheme, base.netloc, parts.path, parts.query, ""))
        try:
            async with aiohttp.ClientSession(
                **aiohttp_tracing("storage"), timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS),
            ) as session, session.request(
                link["method"], URL(url, encoded=True), headers=link["headers"], data=data, allow_redirects=False,
            ) as answer:
                _answered(answer.status)
        except (aiohttp.ClientError, TimeoutError, OSError):
            # The error can carry the link.
            raise StorageBusy(None) from None

    async def _post(
        self, org_id: str, route: str, body: dict[str, object], *, timeout: float = _TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        if not org_id:
            raise ValueError("a storage call needs an org")
        token = await generate_jwt(
            self._config, {"orgId": org_id, "scopes": ["storage:token"]}, timedelta(minutes=5),
        )
        url = f"{await self._documents._storage_url()}{_ROUTES}/{route}"
        try:
            async with aiohttp.ClientSession(
                **aiohttp_tracing("storage"), timeout=aiohttp.ClientTimeout(total=min(timeout, _TIMEOUT_SECONDS)),
            ) as session, session.post(
                url, json=body, headers=inject_request_headers({"Authorization": f"Bearer {token}"}),
                allow_redirects=False,
            ) as answer:
                _answered(answer.status)
                return await answer.json()
        except (aiohttp.ClientError, TimeoutError, OSError) as error:
            raise StorageBusy(None) from error


__all__ = ["CANNOT_STORE", "CANNOT_STORE_MESSAGE", "StorageBusy", "StorageElsewhere", "StorageRejected", "UploadStorage"]
