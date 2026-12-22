"""`POST /with-files`: a new skill and its files in one save, over a real store and through FastAPI's multipart
parsing. A refused file is named in the answer and nothing is stored."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agent_loop_lib.modules.providers.skills.validator import (
    MAX_RESOURCE_FILE_BYTES,
)
from app.agents.agent_loop.skills.resource_blobs import configure_skill_resource_blobs
from app.api.middlewares.auth import AuthRejected
from app.api.routes.skills import SKILL_FILES_UNAVAILABLE, create_skill_with_files
from tests.support.bound_org import bind_test_org
from tests.unit.api.routes.test_skill_file_routes import (
    ORG,
    _AdmitsAll,
    _client,
    _FailingBlobs,
    _oauth_request,
    _req,
    _scope_check,
)
from tests.unit.api.routes.test_skills_custom_lifecycle import _LifecycleGraphProvider

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi.testclient import TestClient

    from tests.support.skill_blobs import InMemorySkillResourceBlobs


@pytest.fixture
def graph() -> _LifecycleGraphProvider:
    g = _LifecycleGraphProvider()
    g._users["asha"] = g._col("users")["asha-key"] = {"_key": "asha-key", "userId": "asha", "orgId": ORG}
    return g


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    yield from bind_test_org(ORG)


@pytest.fixture
def live() -> Iterator[None]:
    with patch("app.api.routes.skills.is_skills_enabled", new=AsyncMock(return_value=True)):
        yield


@pytest.fixture
def failing_blobs() -> Iterator[_FailingBlobs]:
    blobs = _FailingBlobs(fail_from=10**9)
    configure_skill_resource_blobs(blobs)
    yield blobs
    configure_skill_resource_blobs(None)


_SKILLS = "agentSkills"
_PDF = b"%PDF-1.7\n\xff\xfe binary"
_POLICY = "app.services.skills.binary_resources.binary_resource_policy"


def _payload(name: str = "deck", **extra: Any) -> str:  # noqa: ANN401
    return json.dumps({"name": name, "description": "Builds decks", "body": "Use the template.", **extra})


def _create(
    client: TestClient, files: list[tuple[str, bytes]], *, payload: str | None = None, paths: Any = None,  # noqa: ANN401
) -> Any:  # noqa: ANN401
    data = {
        "payload": payload if payload is not None else _payload(),
        "paths": json.dumps([p for p, _ in files] if paths is None else paths),
    }
    parts = [("files", (p.rsplit("/", 1)[-1], b, "application/octet-stream")) for p, b in files]
    return client.post("/api/v1/skills/with-files", data=data, files=parts or None)


def _stored(graph: _LifecycleGraphProvider, name: str = "deck") -> dict[str, Any] | None:
    return graph._col(_SKILLS).get(f"{ORG}_{name}")


@pytest.mark.usefixtures("live")
class TestCreateWithFiles:
    def test_text_and_binary_files_are_stored_with_the_skill_in_one_save(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        client = _client(graph)
        with patch(_POLICY, return_value=_AdmitsAll()):
            resp = _create(client, [("notes.md", "é notes".encode()), ("assets/form.pdf", _PDF)])
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["name"] == "deck"
        doc = _stored(graph)
        assert doc is not None
        assert sorted(doc["resourcePaths"]) == ["assets/form.pdf", "notes.md"]
        assert doc["version"] == "1.0.0"  # one save, one version
        notes = client.get("/api/v1/skills/deck/resource", params={"path": "notes.md"})
        assert (notes.status_code, notes.text) == (200, "é notes")
        pdf = client.get("/api/v1/skills/deck/resource", params={"path": "assets/form.pdf"})
        assert pdf.content == _PDF
        assert "description: Builds decks" in doc["content"]

    def test_no_files_creates_the_skill_as_post_does(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        resp = _create(_client(graph), [])
        assert resp.status_code == 201, resp.text
        assert _stored(graph) is not None
        assert skill_blobs.puts == 0

    def test_a_refused_file_is_415_naming_it_and_nothing_is_created(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        with patch(_POLICY, return_value=None):
            resp = _create(_client(graph), [("notes.md", b"notes"), ("assets/form.pdf", _PDF)])
        assert resp.status_code == 415
        assert resp.json()["detail"] == {"message": "assets/form.pdf: Only text files can be added to a skill.",
                                         "path": "assets/form.pdf"}
        assert _stored(graph) is None
        assert skill_blobs.puts == 0

    @pytest.mark.parametrize("path", ["../escape.md", "/abs.md", "a\\b.md", "SKILL.md", "a/./b.md"])
    def test_a_bad_path_is_400_naming_it_before_any_file_is_read(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs, path: str,
    ) -> None:
        resp = _create(_client(graph), [("ok.md", b"fine"), (path, b"x")])
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"]["path"] == path
        assert _stored(graph) is None
        assert skill_blobs.puts == 0

    def test_a_path_sent_twice_is_400(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        resp = _create(_client(graph), [("a.md", b"1"), ("a.md", b"2")])
        assert resp.status_code == 400
        assert resp.json()["detail"]["path"] == "a.md"
        assert _stored(graph) is None

    @pytest.mark.parametrize("paths", [["a.md", "b.md"], [], "not json", {"a.md": 1}, [1]])
    def test_paths_that_do_not_match_the_files_are_400(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs, paths: Any,  # noqa: ANN401
    ) -> None:
        raw = paths if isinstance(paths, str) else json.dumps(paths)
        data = {"payload": _payload(), "paths": raw}
        resp = _client(graph).post(
            "/api/v1/skills/with-files", data=data, files=[("files", ("a.md", b"a", "text/plain"))],
        )
        assert resp.status_code == 400, resp.text
        assert _stored(graph) is None

    @pytest.mark.parametrize("payload", ["{", json.dumps({"name": "deck", "body": "x"}), json.dumps([])])
    def test_a_payload_that_is_not_a_skill_is_400(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs, payload: str,
    ) -> None:
        resp = _create(_client(graph), [("a.md", b"a")], payload=payload)
        assert resp.status_code == 400
        assert resp.json()["detail"].startswith("Invalid skill payload")
        assert _stored(graph) is None

    def test_a_missing_name_is_400_as_post_answers(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        resp = _create(_client(graph), [("a.md", b"a")], payload=_payload(name=" "))
        assert (resp.status_code, resp.json()["detail"]) == (400, "'name' is required to create a skill.")

    def test_a_name_in_use_is_409_and_the_skill_keeps_its_files(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        client = _client(graph)
        assert _create(client, [("first.md", b"first")]).status_code == 201
        before, puts = dict(_stored(graph) or {}), skill_blobs.puts
        again = _create(client, [("second.md", b"second")])
        assert again.status_code == 409
        assert _stored(graph) == before
        assert skill_blobs.puts == puts

    def test_storage_failing_midway_is_503_and_leaves_no_skill(
        self, graph: _LifecycleGraphProvider, failing_blobs: _FailingBlobs,
    ) -> None:
        client = _client(graph)
        failing_blobs.fail_from = 2  # the second file
        down = _create(client, [("a.md", b"a"), ("b.md", b"b"), ("c.md", b"c")])
        assert (down.status_code, down.json()) == (503, {"detail": SKILL_FILES_UNAVAILABLE})
        assert _stored(graph) is None
        assert not graph._col("agentSkillVersions")
        failing_blobs.fail_from = 10**9
        assert _create(client, [("a.md", b"a"), ("b.md", b"b"), ("c.md", b"c")]).status_code == 201


def _part(data: bytes) -> MagicMock:
    file = MagicMock()
    file.read = AsyncMock(return_value=data)
    return file


class TestReadBounded:
    async def test_a_file_past_the_cap_is_413_naming_it_and_never_read_whole(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        small, big = _part(b"notes"), _part(b"a" * (MAX_RESOURCE_FILE_BYTES + 1))
        with pytest.raises(HTTPException) as refused:
            await create_skill_with_files(
                _req(graph, "asha"), _payload(), json.dumps(["notes.md", "assets/big.bin"]), [small, big],
            )
        assert refused.value.status_code == 413
        assert refused.value.detail == {
            "message": "assets/big.bin: too large (25.0 MB, limit 25 MB)", "path": "assets/big.bin",
        }
        big.read.assert_awaited_once_with(MAX_RESOURCE_FILE_BYTES + 1)
        assert _stored(graph) is None
        assert skill_blobs.puts == 0

    async def test_the_per_skill_cap_counts_every_file_and_stores_nothing(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        half = b"a" * MAX_RESOURCE_FILE_BYTES
        with pytest.raises(HTTPException) as refused:
            await create_skill_with_files(
                _req(graph, "asha"), _payload(), json.dumps(["one.txt", "two.txt"]), [_part(half), _part(half)],
            )
        assert refused.value.status_code == 400
        assert "SKILL.md total" in refused.value.detail
        assert _stored(graph) is None
        assert skill_blobs.puts == 0

    async def test_a_bad_path_reads_no_file(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        part = _part(b"x")
        with pytest.raises(HTTPException) as refused:
            await create_skill_with_files(_req(graph, "asha"), _payload(), json.dumps(["../x.md"]), [part])
        assert refused.value.status_code == 400
        part.read.assert_not_awaited()

    async def test_a_name_in_use_is_409_before_any_file_is_read(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        # Another person's skill: hidden from the caller, and still a taken name.
        graph._col(_SKILLS)[f"{ORG}_deck"] = {"_key": f"{ORG}_deck", "name": "deck", "orgId": ORG, "createdBy": "other"}
        part = _part(b"x")
        with pytest.raises(HTTPException) as refused:
            await create_skill_with_files(_req(graph, "asha"), _payload(), json.dumps(["a.md"]), [part])
        assert refused.value.status_code == 409
        assert str(refused.value.detail).startswith("Skill name is unavailable")
        part.read.assert_not_awaited()
        assert skill_blobs.puts == 0

    async def test_a_name_taken_while_the_files_are_read_is_still_409(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        part = _part(b"x")

        async def read_while_another_creates(_size: int) -> bytes:
            graph._col(_SKILLS)[f"{ORG}_deck"] = {"_key": f"{ORG}_deck", "name": "deck", "orgId": ORG}
            return b"x"

        part.read = AsyncMock(side_effect=read_while_another_creates)
        with pytest.raises(HTTPException) as refused:
            await create_skill_with_files(_req(graph, "asha"), _payload(), json.dumps(["a.md"]), [part])
        assert refused.value.status_code == 409
        assert skill_blobs.puts == 0

    async def test_a_builtin_name_reads_no_file(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        part = _part(b"x")
        with patch("app.api.routes.skills._reject_if_builtin_name", side_effect=HTTPException(status_code=403)), \
                pytest.raises(HTTPException) as refused:
            await create_skill_with_files(_req(graph, "asha"), _payload(name="docx"), json.dumps(["a.md"]), [part])
        assert refused.value.status_code == 403
        part.read.assert_not_awaited()


async def test_the_route_requires_skill_write() -> None:
    check = _scope_check("/with-files", "POST")
    await check(_oauth_request("skill:write"))
    with pytest.raises(AuthRejected) as refused:
        await check(_oauth_request("skill:read"))
    assert refused.value.status_code == 403
