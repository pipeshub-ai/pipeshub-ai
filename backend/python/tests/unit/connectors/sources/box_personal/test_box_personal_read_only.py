"""The Box Personal connector only reads Box, enforced where each request leaves the process, as for Box.

Its app holds Box's read-write scope ("Write all files and folders"), which Box ties downloads to, so the scope proves
nothing: every client the connector builds (the stored-token SDK client's requests session, a file stream's download
session) is built on its read-only guard, and a write refused anywhere fails the operation that made it.
"""

from __future__ import annotations

import contextlib
import io
from typing import Any
from unittest.mock import AsyncMock

import box_sdk_gen
import pytest
import requests
from box_personal_fakes import World
from box_sdk_gen.networking.fetch_options import FetchOptions
from requests.adapters import HTTPAdapter

from app.sources.client.box.box import BoxClient, BoxStoredTokenConfig
from app.sources.client.http.read_only import ReadOnlyGuard, SourceWriteRefused
from tests.support.read_only_census import (
    ClientCensus,
    assert_every_client_refuses_writes,
    read_body_offline,
)

FILE = "https://api.box.com/2.0/files/1"


class BoxNet(HTTPAdapter):
    """The network behind the guard: records what reached it and answers 200 with a file."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []

    def send(self, request: requests.PreparedRequest, *_args: object, **_kwargs: object) -> requests.Response:
        self.sent.append((request.method or "", request.url or ""))
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"id": "1", "type": "file"}'
        response.headers["content-type"] = "application/json"
        response.request, response.url = request, request.url or ""
        return response


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(monkeypatch)
    await w.sign_in()
    return w


@pytest.fixture
def guard() -> ReadOnlyGuard:
    return ReadOnlyGuard("Box")


async def _stored_token_client(guard: ReadOnlyGuard) -> tuple[Any, requests.Session, BoxNet]:
    """The client the connector builds, its last hop answered by a fake network."""
    holder = (await BoxClient.build_with_config(BoxStoredTokenConfig("access-1", read_only=guard))).get_client()
    raw = await holder.create_client()
    session = holder.network_session.network_client.requests_session  # type: ignore[union-attr]
    net = BoxNet()
    session.adapters["https://"]._inner = net
    return raw, session, net


class TestEveryClientRefusesWrites:
    async def test_the_client_set_up_builds_and_a_file_stream(
        self, world: World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        connector = world.connector
        monkeypatch.setattr(connector, "_fetch_oauth_config_by_id",
                            AsyncMock(return_value={"config": {"clientId": "c", "clientSecret": "s"}}))
        world.box.add("f1", "file", "plan.pdf")
        await world.sync()
        census = ClientCensus().watch(monkeypatch)

        assert await connector.init()
        connector.data_source = world.box  # the account answers in memory from here on
        await read_body_offline(await connector.stream_record(world.store.records["f1"]), monkeypatch)

        assert census.sessions and census.aiohttp_sessions
        assert await assert_every_client_refuses_writes(census, monkeypatch) >= 2


class TestARefusedWriteFailsTheOperation:
    """A write refused while an operation ran fails it, even where the code that sent it caught the refusal."""

    @staticmethod
    def _caught_write(connector: Any) -> None:  # noqa: ANN401
        with contextlib.suppress(SourceWriteRefused):
            connector._read_only.check("DELETE", FILE)

    async def test_a_sync(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        connector = world.connector
        original = connector._sync

        async def planted() -> None:
            self._caught_write(connector)
            await original()

        monkeypatch.setattr(connector, "_sync", planted)
        with pytest.raises(SourceWriteRefused):
            await world.sync()

    async def test_a_reindex(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        world.box.add("f1", "file", "plan.pdf")
        await world.sync()
        record = world.store.records["f1"]
        connector = world.connector
        original = type(connector)._reindex

        async def planted(self_: Any, records: list[Any]) -> None:  # noqa: ANN401
            self._caught_write(self_)
            await original(self_, records)

        monkeypatch.setattr(type(connector), "_reindex", planted)
        with pytest.raises(SourceWriteRefused):
            await connector.reindex_records([record])

    async def test_a_stream(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        world.box.add("f1", "file", "plan.pdf")
        await world.sync()
        connector = world.connector
        original = connector.get_signed_url

        async def planted(record: Any) -> str | None:  # noqa: ANN401
            self._caught_write(connector)
            return await original(record)

        monkeypatch.setattr(connector, "get_signed_url", planted)
        with pytest.raises(SourceWriteRefused):
            await connector.stream_record(world.store.records["f1"])


class TestTheStoredTokenClientRefusesWrites:
    """The Box attacks the Box client is tested against, through the client Box Personal builds."""

    @pytest.mark.parametrize("verb", ["delete", "Delete", "put", "options", "post", "PATCH"])
    async def test_every_verb_that_is_not_a_read(self, guard: ReadOnlyGuard, verb: str) -> None:
        _, session, net = await _stored_token_client(guard)
        with pytest.raises(SourceWriteRefused):
            session.request(verb, FILE)
        assert net.sent == []

    async def test_every_send_form(self, guard: ReadOnlyGuard) -> None:
        _, s, net = await _stored_token_client(guard)
        forms = [
            lambda: s.delete(FILE),
            lambda: s.send(s.prepare_request(requests.Request("PUT", FILE, json={}))),
            lambda: s.adapters["https://"].send(requests.Request("POST", "https://api.box.com/2.0/folders").prepare()),
            lambda: s.get_adapter("http://api.box.com").send(requests.Request("DELETE", "http://api.box.com/2.0/files/1").prepare()),
            lambda: s.post("https://upload.box.com/api/2.0/files/content", data=b"x"),
            lambda: s.get(FILE, headers={"X-HTTP-Method-Override": "DELETE"}),
        ]
        for form in forms:
            with pytest.raises(SourceWriteRefused):
                form()
        assert net.sent == []

    async def test_the_sdk_writes_helpers_and_views(self, guard: ReadOnlyGuard) -> None:
        raw, _, net = await _stored_token_client(guard)
        calls = [
            lambda: raw.make_request(FetchOptions(url=FILE, method="delete")),
            lambda: raw.files.delete_file_by_id("1"),
            lambda: raw.files.update_file_by_id("1", name="y"),
            lambda: raw.folders.create_folder("x", box_sdk_gen.CreateFolderParent(id="0")),
            lambda: raw.shared_links_files.add_share_link_to_file("1", "shared_link"),
            lambda: raw.uploads.upload_file(
                box_sdk_gen.UploadFileAttributes(name="x", parent=box_sdk_gen.UploadFileAttributesParentField(id="0")),
                io.BytesIO(b"x")),
            lambda: raw.chunked_uploads.create_file_upload_session("0", 10_000_000, "x"),
            lambda: raw.files.copy_file("1", parent=box_sdk_gen.CopyFileParent(id="0")),
            lambda: raw.trashed_files.restore_file_from_trash("1"),
            lambda: raw.with_extra_headers(extra_headers={"X-HTTP-Method-Override": "DELETE"}).files.get_file_by_id("1"),
            lambda: raw.with_as_user_header("42").files.delete_file_by_id("1"),
        ]
        for call in calls:
            with pytest.raises(SourceWriteRefused):
                call()
        assert net.sent == []

    async def test_a_read_still_goes_out(self, guard: ReadOnlyGuard) -> None:
        raw, _, net = await _stored_token_client(guard)
        raw.files.get_file_by_id("1")
        assert [method for method, _ in net.sent] == ["GET"]
