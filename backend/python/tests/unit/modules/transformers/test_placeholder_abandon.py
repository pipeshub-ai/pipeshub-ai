"""A cloud upload that made a placeholder and then failed asks storage to remove the placeholder."""
from __future__ import annotations

import contextlib
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from app.modules.transformers import blob_storage as bs_mod
from app.modules.transformers.blob_storage import BlobStorage

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator


@pytest.fixture(autouse=True)
def _no_sleep() -> Iterator[AsyncMock]:
    with patch.object(bs_mod.asyncio, "sleep", AsyncMock()) as sleep:
        yield sleep


@pytest.fixture(autouse=True)
def _session() -> Iterator[None]:
    with patch.object(bs_mod, "get_shared_session", return_value=_session_answering(404)):
        yield


def _blob(*, signed_url: str | None = "https://bucket/put", put_error: Exception | None = None) -> BlobStorage:
    blob = BlobStorage(logger=MagicMock(), config_service=MagicMock(), graph_provider=MagicMock())
    blob._get_auth_and_config = AsyncMock(return_value=({"Authorization": "Bearer t"}, "http://gw", "s3"))
    blob._create_placeholder = AsyncMock(return_value={"_id": "doc-1"})
    blob._get_signed_url = AsyncMock(return_value={"signedUrl": signed_url} if signed_url else {})
    blob._upload_to_signed_url = AsyncMock(side_effect=put_error)
    blob._upload_raw_to_signed_url = AsyncMock(side_effect=put_error)
    blob._abandon_placeholder = AsyncMock()
    return blob


async def _run(blob: BlobStorage, site: str) -> None:
    with contextlib.suppress(Exception):
        if site == "record":
            await blob.save_record_to_storage("org-1", "r1", "vr-1", {"a": 1})
        elif site == "binary":
            await blob.save_binary_to_storage("org-1", "r1", "f.pdf", "pdf", "application/pdf", b"%PDF")
        elif site == "metadata":
            await blob._create_metadata_document("org-1", "r1", "vr-1", {"a": 1})
        elif site == "conversation":
            await blob.save_conversation_file_to_storage("org-1", "c1", "q.csv", b"a,b")
        else:
            await blob.save_versioned_artifact_to_storage("org-1", "c1", "a.txt", b"x")


SITES = ["record", "binary", "metadata", "conversation", "artifact"]


@pytest.mark.parametrize("site", SITES)
async def test_missing_signed_url_abandons_placeholder(site: str) -> None:
    blob = _blob(signed_url=None)
    await _run(blob, site)
    blob._abandon_placeholder.assert_awaited_once()
    assert blob._abandon_placeholder.await_args.args[1:] == ("http://gw", {"Authorization": "Bearer t"}, "doc-1")


@pytest.mark.parametrize("site", SITES)
async def test_put_failure_abandons_placeholder(site: str) -> None:
    blob = _blob(put_error=aiohttp.ClientError("put refused"))
    await _run(blob, site)
    blob._abandon_placeholder.assert_awaited_once()


@pytest.mark.parametrize("site", SITES)
async def test_successful_upload_keeps_placeholder(site: str) -> None:
    blob = _blob()
    await _run(blob, site)
    blob._abandon_placeholder.assert_not_awaited()


def _session_answering(status: int, *, raises: Exception | None = None) -> MagicMock:
    calls: list[str] = []

    @asynccontextmanager
    async def _req(url: str, **_kwargs: object) -> AsyncIterator[object]:
        calls.append(url)
        if raises is not None:
            raise raises
        response = MagicMock(status=status, content_type="application/json")
        response.json = AsyncMock(return_value={})
        yield response

    session = MagicMock()
    session.post = _req
    session.get = _req
    session.calls = calls
    return session


async def test_abandon_posts_to_the_storage_route() -> None:
    blob = BlobStorage(logger=MagicMock(), config_service=MagicMock(), graph_provider=MagicMock())
    session = _session_answering(200)
    await blob._abandon_placeholder(session, "http://gw", {}, "doc-1")
    assert session.calls == ["http://gw/api/v1/document/internal/doc-1/abandonUnstored"]


@pytest.mark.parametrize("raises", [None, aiohttp.ClientError("down")])
async def test_abandon_failure_never_raises(raises: Exception | None) -> None:
    blob = BlobStorage(logger=MagicMock(), config_service=MagicMock(), graph_provider=MagicMock())
    await blob._abandon_placeholder(_session_answering(409, raises=raises), "http://gw", {}, "doc-1")
    blob.logger.warning.assert_called_once()
