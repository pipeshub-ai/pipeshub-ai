"""``/uploads``, ``/uploads/complete`` and ``/uploads/abort`` through the connectors service's own app.

The binding, the stores and the storage service are fakes; authentication, the flag gate, the decoder, the places,
``content`` and the answers are the real ones.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app import connectors_main
from app.connectors.sources.custom_source import contract, places
from app.connectors.sources.custom_source.upload_storage import CANNOT_STORE
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from app.services.storage_documents import StorageUploadError
from tests.support.openapi_spec import openapi_spec
from tests.unit.connectors.sources.custom_source.test_router import (
    ORG,
    SOURCE,
    matches_spec,
    reason,
    token,
    world,  # noqa: F401 - the app fixture
)
from tests.unit.connectors.sources.custom_source.upload_fakes import (
    DAY,
    Storage,
)
from tests.unit.connectors.sources.custom_source.upload_fakes import World as Files

if TYPE_CHECKING:
    from tests.unit.connectors.sources.custom_source.test_router import World

LINKS = "https://bucket.test/"


class LinkedStorage(Storage):
    """The fake storage with links that are addresses, so an answer can carry one."""

    async def sign(self, org_id: str, **body: object) -> dict:
        link = await super().sign(org_id, **body)
        return {**link, "url": LINKS + "/".join(link["url"])}

    def send(self, url: str, data: bytes) -> None:
        self.sent[tuple(url.removeprefix(LINKS).split("/"))] = data


@pytest.fixture
def files(world: World) -> Files:  # noqa: F811
    files = Files()
    files.storage = files.content._storage = LinkedStorage()
    files.rows.sources[ORG, SOURCE] = "ingest-client"
    world.writer._content = files.content
    return files


def one(external_id: str = "file-1", data: bytes = b"hello", name: str = "a.txt", **more: object) -> dict:
    return {"entity": "item", "id": external_id, "fileName": name, "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), **more}


async def asked(world: World, *entries: dict) -> list[dict]:  # noqa: F811
    answer = await world.post("/uploads", {"uploads": list(entries)})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    matches_spec("IngestUploadAnswer", body)
    assert body["failed"] == sum("error" in r for r in body["results"])
    return body["results"]


async def finished(world: World, *ids: str, route: str = "/uploads/complete") -> list[dict]:  # noqa: F811
    answer = await world.post(route, {"uploads": list(ids)})
    assert answer.status_code == 200, answer.text
    matches_spec("IngestUploadAnswer", answer.json())
    return answer.json()["results"]


def code(result: dict) -> str | None:
    return result.get("error", {}).get("code")


async def test_ask_send_finish(world: World, files: Files) -> None:  # noqa: F811
    [waiting] = await asked(world, one())
    assert {k: waiting[k] for k in ("index", "entity", "id", "result", "method", "expiresInSeconds")} == {
        "index": 0, "entity": "item", "id": "file-1", "result": "waiting", "method": "PUT", "expiresInSeconds": 900,
    }
    assert waiting["url"].startswith(LINKS)

    files.storage.send(waiting["url"], b"hello")
    [ready] = await finished(world, waiting["uploadId"])
    assert (ready["result"], ready["uploadId"], ready["index"]) == ("ready", waiting["uploadId"], 0)
    assert ready["contentRef"].startswith("cref_")

    [again] = await asked(world, one())
    assert (again["result"], again["uploadId"]) == ("ready", waiting["uploadId"]) and "url" not in again


async def test_the_published_examples_have_the_keys_of_the_answers(world: World, files: Files) -> None:  # noqa: F811
    """Somebody who writes a client from the description reads the fields its examples show."""
    def published(route: str, example: str) -> dict:
        post = openapi_spec()["paths"]["/connectors/{connectorId}/ingest" + route]["post"]
        return post["responses"]["200"]["content"]["application/json"]["examples"][example]["value"]

    async def answered(route: str, *uploads: object) -> dict:
        answer = await world.post(route, {"uploads": list(uploads)})
        assert answer.status_code == 200, answer.text
        return answer.json()

    def keys(body: dict) -> tuple[set[str], set[str]]:
        [result] = body["results"]
        return set(body), set(result)

    waiting = await answered("/uploads", one())
    assert keys(published("/uploads", "waiting")) == keys(waiting)
    [upload] = waiting["results"]
    files.storage.send(upload["url"], b"hello")
    assert keys(published("/uploads/complete", "ready")) == keys(await answered("/uploads/complete", upload["uploadId"]))
    assert keys(published("/uploads/abort", "removing")) == keys(await answered("/uploads/abort", upload["uploadId"]))


async def test_the_same_file_asked_twice_is_the_same_upload(world: World, files: Files) -> None:  # noqa: F811
    [first] = await asked(world, one())
    [second] = await asked(world, one())
    assert first["uploadId"] == second["uploadId"] and second["result"] == "waiting"


async def test_a_file_the_item_holds_is_unchanged_and_has_a_ref(world: World, files: Files) -> None:  # noqa: F811
    [waiting] = await asked(world, one())
    files.storage.send(waiting["url"], b"hello")
    await finished(world, waiting["uploadId"])
    row = files.rows.uploads[ORG, waiting["uploadId"]]
    async with files.graph.transaction() as tx:
        await files.content.keep(tx, ORG, SOURCE, row.upload_id, row.document_id)
    files.storage.calls.clear()

    [held] = await asked(world, one())

    assert held["result"] == "unchanged" and held["contentRef"].startswith("cref_") and "url" not in held
    assert files.storage.calls == [], "nothing is uploaded, checked or signed"


async def test_an_empty_file(world: World, files: Files) -> None:  # noqa: F811
    [waiting] = await asked(world, one(data=b""))
    files.storage.send(waiting["url"], b"")
    [ready] = await finished(world, waiting["uploadId"])
    assert ready["result"] == "ready"


async def test_what_is_not_what_was_declared_is_refused(world: World, files: Files) -> None:  # noqa: F811
    [waiting] = await asked(world, one())
    [missing] = await finished(world, waiting["uploadId"])
    files.storage.send(waiting["url"], b"HELLO")
    [other_bytes] = await finished(world, waiting["uploadId"])
    files.storage.send(waiting["url"], b"hell")
    [shorter] = await finished(world, waiting["uploadId"])
    assert [code(missing), code(other_bytes), code(shorter)] == ["not_uploaded", "not_uploaded", "size_mismatch"]


async def test_one_bad_entry_does_not_block_the_others(world: World, files: Files) -> None:  # noqa: F811
    results = await asked(
        world, one("a"), one("b", name="a.exe"), one("c", size=2**40), {"entity": "item", "id": "d"},
        one("e", entity="container"), one("f"),
    )
    assert [r["index"] for r in results] == list(range(6))
    assert [code(r) for r in results] == [
        None, "type_not_allowed", "file_too_large", "invalid_entry", "invalid_entry", None,
    ]


@pytest.mark.parametrize("limit", ["unfinishedUploads", "unfinishedUploadBytesPerOrg"])
async def test_the_limits(world: World, files: Files, monkeypatch: pytest.MonkeyPatch, limit: str) -> None:  # noqa: F811
    monkeypatch.setitem(contract.LIMITS, limit, 1 if limit == "unfinishedUploads" else 5)
    first, second = await asked(world, one("a"), one("b"))
    [later] = await asked(world, one("c"))
    assert first["result"] == "waiting"
    for refused in (second, later):
        assert code(refused) == "too_many_uploads" and refused["error"]["retryAfterSeconds"] == 60


@pytest.mark.parametrize("route", ["/uploads/complete", "/uploads/abort"])
async def test_an_id_that_is_not_the_source_s_is_not_found(world: World, files: Files, route: str) -> None:  # noqa: F811
    [waiting] = await asked(world, one())
    row = files.rows.uploads.pop((ORG, waiting["uploadId"]))
    files.rows.uploads[ORG, row.upload_id] = type(row)(**{**row.__dict__, "connector_id": "another"})

    results = await finished(world, waiting["uploadId"], "up_guessed", "doc_1", route=route)

    assert [code(r) for r in results] == ["upload_not_found"] * 3
    assert len({str(r["error"]) for r in results}) == 1, "one answer, whatever the reason"
    assert files.rows.uploads[ORG, row.upload_id].state == "waiting"


async def test_abort(world: World, files: Files) -> None:  # noqa: F811
    [waiting] = await asked(world, one())
    [gone] = await finished(world, waiting["uploadId"], route="/uploads/abort")
    assert (gone["result"], gone["uploadId"]) == ("removing", waiting["uploadId"])


async def test_a_slow_storage_answers_not_processed_in_time(world: World, files: Files) -> None:  # noqa: F811
    [waiting] = await asked(world, one("a"))

    async def never(*_: object, **__: object) -> None:
        await asyncio.sleep(60)

    files.content._budget = 0.2
    files.storage.sign = files.storage.finish = never

    signing = await asyncio.wait_for(asked(world, *(one(f"b{n}") for n in range(25))), 10)
    checking = await asyncio.wait_for(finished(world, waiting["uploadId"]), 10)

    for result in (*signing, *checking):
        assert code(result) == "not_processed" and result["error"]["retryable"]


async def test_a_busy_storage_is_retried_and_says_nothing_about_itself(world: World, files: Files) -> None:  # noqa: F811
    files.storage.busy = [503]
    some = await asked(world, one("a"), one("b"))
    assert [code(r) for r in some].count("not_processed") == 1
    assert all("details" not in r.get("error", {}) for r in some)

    files.storage.busy = [429]
    answer = await world.post("/uploads", {"uploads": [one("c")]})
    assert reason(answer) == (429, "too_many_requests") and answer.headers["retry-after"]

    files.content._storage.upload_limit = AsyncMock(side_effect=StorageUploadError("unread"))
    assert reason(await world.post("/uploads", {"uploads": [one("d")]})) == (503, "server_busy")


@pytest.mark.parametrize("route", ["/uploads", "/uploads/complete", "/uploads/abort"])
async def test_who_is_refused_does_nothing(world: World, files: Files, route: str) -> None:  # noqa: F811
    body = {"uploads": [one() if route == "/uploads" else "up_x"]}

    world.graph.apps[0]["isActive"] = False
    assert reason(await world.post(route, body)) == (409, "source_paused")
    world.graph.apps[0]["isActive"] = True

    files.rows.sources[ORG, SOURCE] = "another-client"
    assert reason(await world.post(route, body)) == (401, "not_authenticated")

    assert (await world.post(route, body, auth=token("openid"))).status_code != 200
    assert files.rows.uploads == {} and files.storage.calls == []

    world.config._nodes[PLATFORM_SETTINGS_KEY]["featureFlags"][CONFIG.ENABLE_CUSTOM_SOURCES] = False
    assert (await world.post(route, body)).status_code == 401, "off, the route takes no push token"


async def test_without_a_writer_the_answer_is_later(world: World, files: Files) -> None:  # noqa: F811
    connectors_main.app.state.custom_source_writer = None
    assert reason(await world.post("/uploads", {"uploads": [one()]})) == (503, "server_busy")


@pytest.mark.parametrize("route", ["/uploads/complete", "/uploads/abort"])
async def test_a_request_that_is_not_a_list_of_ids(world: World, files: Files, route: str) -> None:  # noqa: F811
    for body in ({}, {"uploads": [1]}, {"uploads": ["x"] * 101}, {"uploads": [], "also": 1}):
        assert reason(await world.post(route, body)) == (400, "invalid_request"), body


async def test_uploads_take_an_upload_place(world: World, files: Files, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    taken: list[tuple[places.Places, bool]] = []
    real = places.Places.take

    def take(self: places.Places, org: str, source: str, **kinds: bool) -> object:
        taken.append((self, kinds.get("upload", False)))
        return real(self, org, source, **kinds)

    monkeypatch.setattr(places.Places, "take", take)
    await asked(world, one())
    await finished(world, "up_x")
    await finished(world, "up_x", route="/uploads/abort")
    working = connectors_main.app.state.custom_source_push.places
    assert [upload for pool, upload in taken if pool is working] == [True, True, False]


@pytest.mark.parametrize("path", [
    "/groups", "/containers", "/items", "/items/access", "/delete", "/uploads", "/uploads/complete", "/uploads/abort",
    "/status",
])
async def test_no_push_route_takes_a_file(world: World, files: Files, path: str) -> None:  # noqa: F811
    for media in ("multipart/form-data; boundary=x", "application/octet-stream", "application/pdf"):
        answer = await world.send("POST", path, content=b"--x\r\nbytes", headers={"Content-Type": media})
        assert reason(answer) == (415, "unsupported_media_type"), media
    assert files.storage.calls == [] and world.writer.calls == []


async def test_a_day_later_the_file_is_asked_for_again(world: World, files: Files) -> None:  # noqa: F811
    [first] = await asked(world, one())
    files.now += 4 * DAY
    [again] = await asked(world, one())
    assert again["result"] == "waiting" and again["uploadId"] != first["uploadId"]


async def test_a_storage_that_cannot_keep_files_is_said_when_an_upload_is_started(world: World, files: Files) -> None:  # noqa: F811
    files.storage.stores = False

    answer = await world.post("/uploads", {"uploads": [one()]})

    assert reason(answer) == (409, "not_supported_yet")
    assert "S3" in answer.json()["detail"]["message"] and "Retry-After" not in answer.headers
    assert files.rows.uploads == {} and files.storage.calls == []


async def test_completing_a_file_storage_cannot_keep_is_not_to_be_repeated(world: World, files: Files) -> None:  # noqa: F811
    [link] = await asked(world, one())
    files.storage.refuse[link["uploadId"]] = CANNOT_STORE

    [result] = await finished(world, link["uploadId"])

    assert (result["error"]["code"], result["error"]["retryable"]) == ("not_supported_yet", False)
    assert "S3" in result["error"]["message"]


class LockTimeout(Exception):
    """The source's row was held for longer than a write may wait."""


@pytest.mark.parametrize("step", ["/uploads", "/uploads/complete", "/uploads/abort"])
async def test_a_source_whose_row_stays_held_asks_to_send_again(
    world: World, files: Files, monkeypatch: pytest.MonkeyPatch, step: str,  # noqa: F811
) -> None:
    [link] = await asked(world, one())
    files.storage.send(link["url"], b"hello")
    monkeypatch.setattr(files.content, "lost_its_turn", lambda e: isinstance(e, LockTimeout))
    free = files.content._check_source

    async def held(*_: object) -> None:
        raise LockTimeout

    monkeypatch.setattr(files.content, "_check_source", held)
    entry = one("file-2") if step == "/uploads" else link["uploadId"]
    answer = await world.post(step, {"uploads": [entry]})

    assert reason(answer) == (503, "server_busy")
    assert int(answer.headers["retry-after"]) > 0
    monkeypatch.setattr(files.content, "_check_source", free)  # sent again: nothing was lost
    results = await asked(world, entry) if step == "/uploads" else await finished(world, entry, route=step)
    assert "error" not in results[0]


async def test_one_file_that_lost_its_turn_does_not_decide_the_others(
    world: World, files: Files, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    links = await asked(world, one("file-1"), one("file-2"))
    for link in links:
        files.storage.send(link["url"], b"hello")
    monkeypatch.setattr(files.content, "lost_its_turn", lambda e: isinstance(e, LockTimeout))
    check = files.content._check

    async def held(ctx: object, row: object, left: float) -> object:
        if row.upload_id == links[0]["uploadId"]:
            raise LockTimeout
        return await check(ctx, row, left)

    monkeypatch.setattr(files.content, "_check", held)
    first, second = await finished(world, *(link["uploadId"] for link in links))

    assert (first["error"]["code"], first["error"]["retryable"]) == ("not_processed", True)
    assert second["result"] == "ready"


async def test_a_fault_of_ours_is_still_one(world: World, files: Files, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    async def broken(*_: object) -> None:
        raise ValueError("a bug")

    monkeypatch.setattr(files.content, "lost_its_turn", lambda _e: False)
    monkeypatch.setattr(files.content, "_check_source", broken)
    assert (await world.post("/uploads", {"uploads": [one()]})).status_code == 500
