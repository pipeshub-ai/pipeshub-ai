"""A file pushed to a custom source over its routes, on a real graph store: ask, send, finish, push the item.

Storage is a fake, or a running storage service when CUSTOM_SOURCE_STORAGE_URL and CUSTOM_SOURCE_STORAGE_SECRET (its
scoped token secret) say where it is.

Environment of the stores: as ``test_custom_source_push_routes.py``.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from dataclasses import replace
from typing import TYPE_CHECKING

import aiohttp
import pytest

from app import connectors_main
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.service import config_node_constants
from app.connectors.sources.custom_source import rules
from app.core.org_context import for_org
from tests.integration.graph_db.test_custom_source_push_routes import (
    Source,
    _access,
    source,  # noqa: F401 - the app over one store
)
from tests.unit.connectors.sources.custom_source.upload_fakes import DAY, Storage

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

LIVE_URL = os.environ.get("CUSTOM_SOURCE_STORAGE_URL")
BYTES = b"the renewal of the contract\n"


def _on_azure(link: dict) -> bool:
    return "x-ms-blob-type" in {name.lower() for name in link["headers"]}


class Files:
    """The source's client with a file in hand."""

    def __init__(self, source: Source, storage: Storage | None) -> None:  # noqa: F811
        self.source, self.storage = source, storage
        self.content = connectors_main.app.state.custom_source_writer._content

    async def results(self, path: str, body: dict) -> list[dict]:
        answer = await self.source.send("POST", path, body)
        assert answer.status_code == 200, (path, answer.text)
        return answer.json()["results"]

    async def asked(self, external_id: str, data: bytes = BYTES) -> dict:
        entry = {"entity": "item", "id": external_id, "fileName": "a.txt", "size": len(data),
                 "sha256": hashlib.sha256(data).hexdigest()}
        [result] = await self.results("/uploads", {"uploads": [entry]})
        assert "error" not in result, result
        return result

    async def send(self, link: dict, data: bytes, *, expect: tuple[int, ...] | None = None) -> None:
        if self.storage is not None:
            self.storage.sent[tuple(link["url"])] = data
            return
        async with aiohttp.ClientSession() as session, session.put(link["url"], data=data, headers=link["headers"]) as answer:
            assert answer.status in (expect or ((201,) if _on_azure(link) else (200,))), (answer.status, await answer.text())

    async def finished(self, upload_id: str) -> dict:
        [result] = await self.results("/uploads/complete", {"uploads": [upload_id]})
        return result

    async def checked(self, external_id: str, data: bytes = BYTES) -> dict:
        link = await self.asked(external_id, data)
        await self.send(link, data)
        result = await self.finished(link["uploadId"])
        assert result.get("result") == "ready", result
        return result

    async def pushed(self, external_id: str, ref: str, version: int = 1) -> dict:
        item = {"id": external_id, "version": version, "title": "Renewal", "content": {"contentRef": ref},
                "access": _access(version, "ann")}
        [result] = await self.results("/items", {"items": [item]})
        return result

    async def record(self, external_id: str) -> dict | None:
        world = self.source.world
        node = rules.internal_id(world.org, world.conn, "item", external_id)
        with for_org(world.org, job="custom-source-test"):
            return await world.provider.get_document(node, C.RECORDS.value, raise_on_error=True)


@pytest.fixture
async def files(source: Source) -> AsyncIterator[Files]:  # noqa: F811
    storage = None
    if LIVE_URL:
        nodes = source.config._nodes
        nodes[config_node_constants.ENDPOINTS.value] = {"storage": {"endpoint": LIVE_URL}}
        nodes[config_node_constants.SECRET_KEYS.value] |= {
            "scopedJwtSecret": os.environ["CUSTOM_SOURCE_STORAGE_SECRET"],
        }
    else:
        storage = Storage()
        connectors_main.app.state.custom_source_writer._content._storage = storage
    files = Files(source, storage)
    try:
        yield files
    finally:
        # The pushed items go with the source's rows.
        with for_org(source.world.org, job="custom-source-test"):
            await source.send("POST", "/delete", {"deletes": [
                {"entity": "item", "id": name, "version": 99} for name in ("renewal", "other")
            ]})


async def test_a_file_goes_from_a_link_to_an_item(files: Files) -> None:
    link = await files.asked("renewal")
    assert link["result"] == "waiting" and link["method"] == "PUT"
    await files.send(link, BYTES)
    ready = await files.finished(link["uploadId"])
    assert ready["result"] == "ready", ready

    pushed = await files.pushed("renewal", ready["contentRef"])

    assert (pushed["content"], pushed["access"]) == ("applied", "applied"), pushed
    record = await files.record("renewal")
    assert record["mimeType"] == "text/plain" and record["sizeInBytes"] == len(BYTES)
    world = files.source.world
    assert await world.readers(rules.internal_id(world.org, world.conn, "item", "renewal")) == {"ann"}

    held = await files.asked("renewal")
    assert held["result"] == "unchanged" and held["uploadId"] == link["uploadId"] and "url" not in held
    again = await files.pushed("renewal", held["contentRef"])
    assert "error" not in again and again["content"] == "unchanged", again
    assert (await files.record("renewal"))["storageDocumentId"] == record["storageDocumentId"]


def _document_of(ref: str) -> str:
    body = ref.removeprefix("cref_").split(".")[0]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))[4]


async def test_two_completes_at_once_and_bytes_sent_after_leave_the_checked_file(files: Files) -> None:
    link = await files.asked("renewal")
    await files.send(link, BYTES)

    async def finished() -> dict:
        answer = await files.source.send("POST", "/uploads/complete", {"uploads": [link["uploadId"]]})
        if answer.status_code == 503:  # The other one was making the copy at that moment: ask again.
            assert answer.json()["detail"]["reasonCode"] == "server_busy" and int(answer.headers["Retry-After"]) > 0
            return {"error": {"retryable": True}}
        assert answer.status_code == 200, answer.text
        return answer.json()["results"][0]

    first, second = await asyncio.gather(finished(), finished())
    done = [r for r in (first, second) if r.get("result") == "ready"]
    assert done and all(r.get("error", {}).get("retryable", True) for r in (first, second)), (first, second)
    # Whoever was told to wait sends the very same request and has the same file; the one already ready keeps it.
    again = await files.finished(link["uploadId"])
    assert again.get("result") == "ready", again
    assert len({_document_of(r["contentRef"]) for r in (*done, again)}) == 1
    assert (await files.pushed("renewal", done[0]["contentRef"]))["content"] == "applied"
    document = (await files.record("renewal"))["storageDocumentId"]

    # The link may still be alive. The local disk and S3 take only the bytes it was signed for; Azure takes others too,
    # and they land beside the checked file, never over it.
    await files.send(link, b"THE RENEWAL OF THE CONTRACT\n", expect=(201,) if _on_azure(link) else (400, 403))
    after = await files.finished(link["uploadId"])

    assert after["result"] == "ready", after
    pushed = await files.pushed("renewal", after["contentRef"])
    assert pushed["content"] == "unchanged", pushed
    assert (await files.record("renewal"))["storageDocumentId"] == document


async def test_every_wrong_ref_gives_one_and_the_same_refusal(files: Files) -> None:
    mine = (await files.checked("renewal"))["contentRef"]
    sibling = (await files.checked("other", b"other bytes"))["contentRef"]
    world = files.source.world
    upload_id = (await files.asked("renewal"))["uploadId"]
    with for_org(world.org, job="custom-source-test"):
        async with files.content._store.transaction() as tx:
            [row] = (await files.content._rows.read_uploads(tx.txn, world.org, world.conn, [upload_id])).values()
    sign = files.content._content_ref  # as the server would sign for another source, org or day
    foreign = await sign(replace(row, connector_id="another-source"))
    of_another_org = await sign(replace(row, org_id="0" * 24))
    expired = await sign(replace(row, updated_at=row.updated_at - 2 * DAY))
    guessed = mine[:-4] + ("AAAA" if not mine.endswith("AAAA") else "BBBB")

    errors = []
    for ref in (sibling, foreign, of_another_org, expired, guessed, "cref_x.y"):
        result = await files.pushed("renewal", ref)
        assert "content" not in result, (ref, result)
        errors.append(result["error"])

    assert {e["code"] for e in errors} == {"content_ref_invalid"}
    assert "Upload the file again" in errors[0]["message"]
    assert all(e == errors[0] for e in errors), errors
    assert await files.record("renewal") is None
    assert (await files.pushed("renewal", mine))["content"] == "applied"
