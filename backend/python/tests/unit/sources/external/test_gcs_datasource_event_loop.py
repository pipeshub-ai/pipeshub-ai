"""GCSDataSource must not block the event loop while the synchronous SDK runs."""

import asyncio
import contextvars
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Optional
from unittest.mock import MagicMock

import pytest

from app.sources.external.gcs.gcs import GCSDataSource

SLOW_S = 0.4
request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="unset")


def _slow(result: object, seen: Optional[list] = None) -> Callable[..., object]:
    def call(*_a: object, **_k: object) -> object:
        if seen is not None:
            seen.append(request_id.get())
        time.sleep(SLOW_S)
        return result
    return call


def _bucket() -> MagicMock:
    b = MagicMock()
    b.name = b.id = "bkt"
    b.location = "US"
    b.location_type = "multi-region"
    b.storage_class = "STANDARD"
    b.time_created = b.updated = datetime(2024, 1, 1, tzinfo=timezone.utc)
    b.project_number = 1
    return b


def _make(seen: list) -> GCSDataSource:
    storage = MagicMock()
    blob = MagicMock()
    blob.size = 1
    blob.updated = blob.time_created = None
    blob.download_as_bytes.side_effect = _slow(b"x", seen)
    blob.reload.side_effect = _slow(None, seen)
    blob.generate_signed_url.side_effect = _slow("https://signed", seen)
    blob.download_to_filename.side_effect = _slow(None, seen)
    storage.bucket.return_value.blob.return_value = blob
    storage.list_buckets.side_effect = _slow([_bucket()], seen)
    storage.get_bucket.side_effect = _slow(_bucket(), seen)
    client = MagicMock()
    client.get_storage_client.return_value = storage
    return GCSDataSource(client)


CALLS = {
    "list_buckets": lambda ds: ds.list_buckets(),
    "get_bucket_properties": lambda ds: ds.get_bucket_properties("bkt"),
    "get_blob": lambda ds: ds.get_blob("bkt", "k"),
    "head_blob": lambda ds: ds.head_blob("bkt", "k"),
    "generate_signed_url": lambda ds: ds.generate_signed_url("bkt", "k"),
    "download_blob_to_file": lambda ds: ds.download_blob_to_file("bkt", "k", "/dev/null"),
    "get_bucket_location": lambda ds: ds.get_bucket_location("bkt"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(CALLS))
async def test_event_loop_stays_responsive_during_slow_sdk_call(name: str) -> None:
    ds = _make([])
    ticks = []

    async def ticker() -> None:
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.02)

    t = asyncio.create_task(ticker())
    await asyncio.sleep(0.05)
    started = time.monotonic()
    resp = await CALLS[name](ds)
    elapsed = time.monotonic() - started
    t.cancel()

    assert resp.success, resp.error
    assert elapsed >= SLOW_S * 0.9
    during = [x for x in ticks if started <= x <= started + elapsed]
    # A blocked loop yields ~1 tick; a free loop yields about elapsed / 0.02.
    assert len(during) >= 8, f"{name} blocked the loop: {len(during)} ticks in {elapsed:.2f}s"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(CALLS))
async def test_context_variables_reach_the_worker_thread(name: str) -> None:
    seen: list = []
    ds = _make(seen)
    request_id.set("req-42")
    await CALLS[name](ds)
    assert seen == ["req-42"]
