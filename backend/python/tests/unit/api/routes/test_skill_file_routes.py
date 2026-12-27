"""The skill file routes over a real store, with their guards live: `PUT /{name}/resource/file`,
`GET /{name}/resource` and the three import save routes.

Only Node's role lookup, the feature flag and (where named) the import review are stood in for. The save routes
run through FastAPI (`TestClient`), so their JSON body, multipart file and query string are parsed as in service.
"""

from __future__ import annotations

import io
import json
import zipfile
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.testclient import TestClient

from app.agent_loop_lib.modules.providers.skills.validator import (
    MAX_RESOURCE_FILE_BYTES,
)
from app.agents.agent_loop.skills.builtin_seeder import SEED_IDENTITY
from app.agents.agent_loop.skills.resource_blobs import (
    SkillResourcesUnavailable,
    configure_skill_resource_blobs,
)
from app.api.middlewares.auth import AuthRejected
from app.api.routes import skills as routes
from app.api.routes.skills import (
    SKILL_FILES_UNAVAILABLE,
    PublishRequest,
    ResourceWriteRequest,
    ShareEntry,
    SkillWriteRequest,
    _attachment,
    create_skill,
    get_resource,
    publish_command,
    upload_resource,
    write_resource,
)
from app.services.skills.binary_resources import (
    CheckedFile,
    FileVerdict,
    admitted_content,
    check_file,
)
from app.services.skills.package_importer import SkillPackageImporter
from tests.support.bound_org import bind_test_org, bound_like_auth
from tests.support.skill_blobs import InMemorySkillResourceBlobs
from tests.unit.api.routes.test_skill_commands import TRIAGE
from tests.unit.api.routes.test_skills_custom_lifecycle import (
    _as_role,
    _LifecycleGraphProvider,
    _request,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

ORG = "org-1"
_SKILLS = "agentSkills"
_SKILL_MD = "---\nname: deck\ndescription: Builds decks from our template\n---\nUse the template.\n"


@pytest.fixture
def graph() -> _LifecycleGraphProvider:
    g = _LifecycleGraphProvider()
    for user in ("asha", "bo", "cy"):
        g._users[user] = g._col("users")[f"{user}-key"] = {"_key": f"{user}-key", "userId": user, "orgId": ORG, "fullName": user.title()}
    # Asha owns the Ops team, Bo is a member of it; Cy is in no team.
    g.team_roles[("asha-key", ORG)] = [{"teamId": "ops", "role": "OWNER"}]
    g.team_roles[("bo-key", ORG)] = [{"teamId": "ops", "role": "MEMBER"}]
    g._col("teams")["ops"] = {"name": "Ops", "orgId": ORG}
    return g


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    """The auth middleware binds the verified token's org; the direct-call tests call the route functions."""
    yield from bind_test_org(ORG)


def _req(graph: _LifecycleGraphProvider, user: str) -> MagicMock:
    return _request(user, ORG, graph)


def _file(data: bytes, name: str = "upload") -> UploadFile:
    return UploadFile(io.BytesIO(data), filename=name)


def _unread_file() -> MagicMock:
    file = MagicMock()
    file.read = AsyncMock(return_value=b"never read")
    return file


async def _personal_skill(graph: _LifecycleGraphProvider, user: str = "asha", name: str = "deck") -> None:
    resp = await create_skill(_req(graph, user), SkillWriteRequest(name=name, description="Builds decks", body="Use it."))
    assert resp.status_code == 201


def _doc(graph: _LifecycleGraphProvider, name: str) -> dict[str, Any]:
    return graph._col(_SKILLS)[f"{ORG}_{name}"]


class _AdmitsAll:
    def admits(self, path: str, data: bytes) -> bool:
        return True


# --- Who may upload a file (AP-05, AP-06, AP-07) ------------------------------------------------------------


class TestUploadGuards:
    async def test_another_users_personal_skill_is_not_found_and_no_byte_is_read(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        file = _unread_file()
        with pytest.raises(HTTPException) as refused:
            await upload_resource(_req(graph, "cy"), "deck", path="notes.md", file=file)
        assert (refused.value.status_code, refused.value.detail) == (404, "Skill not found.")
        file.read.assert_not_awaited()
        assert skill_blobs.puts == 0

    async def test_a_team_viewer_is_refused_and_an_editor_and_the_owner_may_upload(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        asha = _req(graph, "asha")
        await create_skill(asha, TRIAGE)
        await publish_command(asha, "triage", PublishRequest(shares=[
            ShareEntry(target="team", id="ops", role="viewer"), ShareEntry(target="user", id="cy", role="editor"),
        ]))
        file = _unread_file()
        with pytest.raises(HTTPException) as refused:
            await upload_resource(_req(graph, "bo"), "triage", path="notes.md", file=file)
        assert refused.value.status_code == 403
        assert refused.value.detail.startswith("This skill is shared with you to use")
        file.read.assert_not_awaited()
        assert (await upload_resource(_req(graph, "cy"), "triage", path="a.md", file=_file(b"x"))).status_code == 200
        ok = await upload_resource(asha, "triage", path="notes.md", file=_file(b"runbook notes"))
        assert ok.status_code == 200

    async def test_an_org_viewer_is_refused_whatever_their_org_role(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        asha = _req(graph, "asha")
        await create_skill(asha, TRIAGE)
        await publish_command(asha, "triage", PublishRequest(scope="org"))
        cy = _req(graph, "cy")
        for role in ("member", "admin"):
            with _as_role(role), pytest.raises(HTTPException) as refused:
                await upload_resource(cy, "triage", path="notes.md", file=_unread_file())
            assert refused.value.status_code == 403

    async def test_a_builtin_skill_takes_no_upload_and_its_files_stay_readable(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        asha = _req(graph, "asha")
        await _personal_skill(graph, name="seeded-builtin")
        await upload_resource(asha, "seeded-builtin", path="notes.md", file=_file(b"pack notes"))
        _doc(graph, "seeded-builtin").update(source="builtin", createdBy=SEED_IDENTITY)  # as the seeder writes it
        puts = skill_blobs.puts
        file = _unread_file()
        with pytest.raises(HTTPException) as refused:
            await upload_resource(asha, "seeded-builtin", path="notes.md", file=file)
        assert refused.value.status_code == 403
        assert refused.value.detail == "'seeded-builtin' is a built-in skill and cannot be modified."
        file.read.assert_not_awaited()
        assert skill_blobs.puts == puts
        assert (await get_resource(asha, "seeded-builtin", path="notes.md")).body == b"pack notes"


# --- Size limits at the route (AP-14, AP-49, AP-50) ---------------------------------------------------------


class TestUploadLimits:
    async def test_a_file_at_the_cap_is_stored_and_one_byte_more_is_413(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        asha = _req(graph, "asha")
        at_cap = b"a" * MAX_RESOURCE_FILE_BYTES
        assert (await upload_resource(asha, "deck", path="assets/big.txt", file=_file(at_cap))).status_code == 200
        assert len((await get_resource(asha, "deck", path="assets/big.txt")).body) == MAX_RESOURCE_FILE_BYTES

        over = MagicMock()
        over.read = AsyncMock(return_value=at_cap + b"a")
        puts = skill_blobs.puts
        with pytest.raises(HTTPException) as refused:
            await upload_resource(asha, "deck", path="assets/other.txt", file=over)
        assert (refused.value.status_code, refused.value.detail) == (
            413, {"message": "assets/other.txt: too large (25.0 MB, limit 25 MB)", "path": "assets/other.txt"},
        )
        over.read.assert_awaited_once_with(MAX_RESOURCE_FILE_BYTES + 1)  # never read whole
        assert skill_blobs.puts == puts

    async def test_the_per_skill_cap_counts_skill_md_and_refuses_before_storing(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        asha = _req(graph, "asha")
        half = b"a" * MAX_RESOURCE_FILE_BYTES
        await upload_resource(asha, "deck", path="assets/one.txt", file=_file(half))
        puts = skill_blobs.puts
        # 25 MiB + 25 MiB is the per-skill cap exactly; SKILL.md takes it over.
        with pytest.raises(HTTPException) as refused:
            await upload_resource(asha, "deck", path="assets/two.txt", file=_file(half))
        assert refused.value.status_code == 400
        assert "SKILL.md total" in refused.value.detail
        assert skill_blobs.puts == puts
        assert _doc(graph, "deck")["resourcePaths"] == ["assets/one.txt"]


# --- Replacing a file when storage fails (AP-38) ------------------------------------------------------------


class _FailingBlobs(InMemorySkillResourceBlobs):
    """Stores files until ``fail_from`` puts have been made, then refuses every put."""

    def __init__(self, fail_from: int) -> None:
        super().__init__()
        self.fail_from = fail_from

    async def put(self, org_id: str, skill_key: str, path: str, data: bytes, content_type: str) -> str:
        if self.puts + 1 >= self.fail_from:
            raise SkillResourcesUnavailable("the storage service did not store a skill file")
        return await super().put(org_id, skill_key, path, data, content_type)


@pytest.fixture
def failing_blobs() -> Iterator[_FailingBlobs]:
    blobs = _FailingBlobs(fail_from=10**9)
    configure_skill_resource_blobs(blobs)
    yield blobs
    configure_skill_resource_blobs(None)


class TestReplaceWhenStorageFails:
    async def test_the_old_file_version_and_timestamp_are_kept(
        self, graph: _LifecycleGraphProvider, failing_blobs: _FailingBlobs,
    ) -> None:
        await _personal_skill(graph)
        asha = _req(graph, "asha")
        await upload_resource(asha, "deck", path="notes.md", file=_file(b"first"))
        before = {k: _doc(graph, "deck").get(k) for k in ("version", "updatedAtTimestamp", "resourceDocIds")}
        failing_blobs.fail_from = failing_blobs.puts + 1
        with pytest.raises(SkillResourcesUnavailable):  # 503 on the router (`_SkillRoute`)
            await upload_resource(asha, "deck", path="notes.md", file=_file(b"second"))
        assert {k: _doc(graph, "deck").get(k) for k in before} == before
        assert (await get_resource(asha, "deck", path="notes.md")).body == b"first"


# --- Download headers (AP-16, AP-17, AP-73, AP-76) ----------------------------------------------------------


class TestDownloadHeaders:
    @pytest.mark.parametrize(
        ("filename", "header"),
        [
            ("deck.pptx", 'attachment; filename="deck.pptx"'),
            ("a;b.docx", 'attachment; filename="a;b.docx"'),
            ("模板.potx", "attachment; filename=\"__.potx\"; filename*=UTF-8''%E6%A8%A1%E6%9D%BF.potx"),
            ("ü.docx", "attachment; filename=\"_.docx\"; filename*=UTF-8''%C3%BC.docx"),
            ('x".pdf', "attachment; filename=\"x_.pdf\"; filename*=UTF-8''x%22.pdf"),
            ("a\\b.pdf", "attachment; filename=\"a_b.pdf\"; filename*=UTF-8''a%5Cb.pdf"),
            ("a\r\nSet-Cookie: x.pdf", "attachment; filename=\"a__Set-Cookie: x.pdf\"; "
                                       "filename*=UTF-8''a%0D%0ASet-Cookie%3A%20x.pdf"),
        ],
    )
    def test_any_file_name_makes_one_valid_header(self, filename: str, header: str) -> None:
        assert _attachment(filename) == header
        header.encode("latin-1")  # what Starlette sends; a CJK name in `filename=` raised here (500)
        assert "\r" not in header and "\n" not in header

    async def test_a_binary_file_with_a_cjk_name_downloads(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        asha = _req(graph, "asha")
        data = b"%PDF-1.7\n\xff\xfe binary"
        with patch("app.services.skills.binary_resources.binary_resource_policy", return_value=_AdmitsAll()):
            await upload_resource(asha, "deck", path="assets/模板.pdf", file=_file(data))
        resp = await get_resource(asha, "deck", path="assets/模板.pdf")
        assert resp.body == data
        assert resp.media_type == "application/octet-stream"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["content-disposition"].endswith("filename*=UTF-8''%E6%A8%A1%E6%9D%BF.pdf")
        assert resp.headers["cache-control"] == "private, no-store"

    async def test_script_bearing_text_is_a_plain_text_download(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        asha = _req(graph, "asha")
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        await upload_resource(asha, "deck", path="assets/logo.svg", file=_file(svg))
        resp = await get_resource(asha, "deck", path="assets/logo.svg")
        assert resp.body == svg
        assert resp.media_type == "text/plain"
        assert resp.headers["content-type"] == "text/plain; charset=utf-8"
        # Never opened inline (an `.svg` or `.html` would run its script), never sniffed, never cached.
        assert resp.headers["content-disposition"] == 'attachment; filename="logo.svg"'
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["cache-control"] == "private, no-store"


# --- A file of a binary kind is never let in as text -----------------------------------------------------------

# A PDF with active content and only 7-bit bytes: it decodes as UTF-8, so a text-first check would store it as text.
_ASCII_PDF = b"%PDF-1.4\n1 0 obj << /OpenAction << /S /JavaScript /JS (app.alert(1)) >> >> endobj\n%%EOF\n"


class _RefusesActivePdfs:
    def admits(self, path: str, data: bytes) -> bool:
        return b"/JavaScript" not in data


class TestBinaryKinds:
    @pytest.mark.parametrize("path", ["assets/form.pdf", "assets/Brand.POTX", "fonts/a.woff2", "assets/logo.png"])
    def test_a_binary_kind_goes_to_the_policy_even_as_utf8(self, path: str) -> None:
        with patch("app.services.skills.binary_resources.binary_resource_policy", return_value=None):
            assert admitted_content(path, b"plain ascii") is None
        with patch("app.services.skills.binary_resources.binary_resource_policy", return_value=_AdmitsAll()):
            assert admitted_content(path, b"plain ascii") == b"plain ascii"

    @pytest.mark.parametrize("path", ["notes.md", "assets/logo.svg", "LICENSE", "schema/a.xsd"])
    def test_any_other_utf8_file_is_text(self, path: str) -> None:
        with patch("app.services.skills.binary_resources.binary_resource_policy", return_value=None):
            assert admitted_content(path, "é".encode()) == "é"

    async def test_an_ascii_pdf_upload_meets_the_policy(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        asha = _req(graph, "asha")
        puts = skill_blobs.puts
        with patch("app.services.skills.binary_resources.binary_resource_policy", return_value=_RefusesActivePdfs()),                 pytest.raises(HTTPException) as refused:
            await upload_resource(asha, "deck", path="assets/js.pdf", file=_file(_ASCII_PDF))
        assert refused.value.status_code == 415
        assert skill_blobs.puts == puts

    async def test_a_pdf_written_as_text_meets_the_policy_too(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        asha = _req(graph, "asha")
        body = ResourceWriteRequest(path="assets/js.pdf", content=_ASCII_PDF.decode())
        with patch("app.services.skills.binary_resources.binary_resource_policy", return_value=None),                 pytest.raises(HTTPException) as refused:
            await write_resource(asha, "deck", body)
        assert refused.value.status_code == 415
        # Admitted, it is kept as the bytes it is, not as text.
        with patch("app.services.skills.binary_resources.binary_resource_policy", return_value=_AdmitsAll()):
            await write_resource(asha, "deck", body)
        resp = await get_resource(asha, "deck", path="assets/js.pdf")
        assert resp.body == _ASCII_PDF and resp.media_type == "application/octet-stream"

    def test_an_archive_entry_of_a_binary_kind_is_skipped_without_a_policy(self) -> None:
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("deck/SKILL.md", _SKILL_MD)
            zf.writestr("deck/assets/js.pdf", _ASCII_PDF)
            zf.writestr("deck/notes.md", "notes")
        with patch("app.services.skills.binary_resources.binary_resource_policy", return_value=None):
            preview = SkillPackageImporter().preview_upload("deck.zip", buf.getvalue())
        assert preview.resources == {"notes.md": "notes"}
        assert preview.skipped_binary_resources == ["assets/js.pdf"]


# --- The save routes through FastAPI (AP-13, AP-23..27, AP-34, AP-36, AP-09) --------------------------------


def _archive(**extra: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", _SKILL_MD)
        archive.writestr("notes.md", "notes")
        archive.writestr("scripts/run.py", "print('hi')")
        for path, data in extra.items():
            archive.writestr(path, data)
    return buffer.getvalue()


def _client(graph: _LifecycleGraphProvider, user: str = "asha") -> TestClient:
    app = FastAPI()
    container = MagicMock()
    container.retrieval_service = AsyncMock(return_value=AsyncMock())
    container.graph_provider = AsyncMock(return_value=graph)
    container.config_service = MagicMock(return_value=MagicMock())
    app.container = container  # type: ignore[attr-defined]

    @app.middleware("http")
    async def authenticated(request: Request, call_next: Any) -> Any:  # noqa: ANN401
        # As the auth middleware does: the verified user on the request, their org bound for the call.
        request.state.user = {"userId": user, "orgId": ORG, "email": f"{user}@example.com"}
        with bound_like_auth(request.state.user):
            return await call_next(request)

    app.include_router(routes.router, prefix="/api/v1/skills")
    return TestClient(app)


@pytest.fixture
def live() -> Iterator[None]:
    """The feature flag on; the import review stood in for (it asks the config store)."""
    with (
        patch("app.api.routes.skills.is_skills_enabled", new=AsyncMock(return_value=True)),
        patch("app.api.routes.skills._import_review", new=AsyncMock(return_value=None)),
    ):
        yield


def _preview_digest(data: bytes) -> str:
    return SkillPackageImporter().preview_upload("deck.zip", data).digest


def _upload_save(client: TestClient, data: bytes, **query: str) -> Any:  # noqa: ANN401
    return client.post(
        "/api/v1/skills/import/upload/save", params=query, files={"file": ("deck.zip", data, "application/zip")},
    )


@pytest.mark.usefixtures("live")
class TestSaveRoutes:
    def test_upload_save_stores_exactly_the_preview(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        client, data = _client(graph), _archive()
        resp = _upload_save(client, data, digest=_preview_digest(data))
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["name"] == "deck"
        assert "review" in body
        assert sorted(_doc(graph, "deck")["resourcePaths"]) == ["notes.md", "scripts/run.py"]
        got = client.get("/api/v1/skills/deck/resource", params={"path": "scripts/run.py"})
        assert (got.status_code, got.text) == (200, "print('hi')")
        # No storage internals reach the client (AP-09).
        listed = json.dumps(body)
        assert "skill-file-" not in listed and "resourceDocIds" not in listed and "resourceSha256" not in listed

    def test_npm_and_url_saves_parse_their_body_and_query(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        preview = SkillPackageImporter().preview_upload("deck.zip", _archive())
        client = _client(graph)
        with (
            patch.object(SkillPackageImporter, "preview_npm", new=AsyncMock(return_value=preview)) as npm,
            patch.object(SkillPackageImporter, "preview_url", new=AsyncMock(return_value=preview)) as url,
        ):
            by_npm = client.post(
                "/api/v1/skills/import/npm/save", json={"command_or_name": "deck-skill"},
                params={"digest": preview.digest, "name": "deck-npm"},
            )
            by_url = client.post(
                "/api/v1/skills/import/url/save", json={"url": "https://example.com/deck.zip"},
                params={"digest": preview.digest, "name": "deck-url"},
            )
        assert (by_npm.status_code, by_url.status_code) == (201, 201), (by_npm.text, by_url.text)
        assert npm.await_args.args[0].name == "deck-skill"
        assert url.await_args.args[0] == "https://example.com/deck.zip"
        assert by_npm.json()["name"] == "deck-npm" and by_url.json()["name"] == "deck-url"
        assert "name: deck-npm" in _doc(graph, "deck-npm")["content"]

    @pytest.mark.parametrize("query", [{}, {"digest": ""}, {"name": "deck"}])
    def test_a_save_without_a_digest_is_400_before_the_source_is_fetched(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs, query: dict[str, str],
    ) -> None:
        client = _client(graph)
        with (
            patch.object(SkillPackageImporter, "preview_npm", new=AsyncMock()) as npm,
            patch.object(SkillPackageImporter, "preview_url", new=AsyncMock()) as url,
            patch.object(SkillPackageImporter, "preview_upload") as upload,
        ):
            answers = [
                client.post("/api/v1/skills/import/npm/save", json={"command_or_name": "deck-skill"}, params=query),
                client.post("/api/v1/skills/import/url/save", json={"url": "https://example.com/x.zip"}, params=query),
                _upload_save(client, _archive(), **query),
            ]
        assert [(a.status_code, a.json()["detail"]) for a in answers] == [(400, "Invalid import parameters.")] * 3
        npm.assert_not_awaited()
        url.assert_not_awaited()
        upload.assert_not_called()
        assert skill_blobs.puts == 0

    @pytest.mark.parametrize("mangle", [str.upper, lambda d: d.removeprefix("sha256:"), lambda d: d + " "])
    def test_only_the_exact_digest_saves(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs, mangle: Any,  # noqa: ANN401
    ) -> None:
        data = _archive()
        resp = _upload_save(_client(graph), data, digest=mangle(_preview_digest(data)))
        assert resp.status_code == 409
        assert resp.json()["detail"] == "The skill changed since it was previewed. Preview it again before saving."
        assert f"{ORG}_deck" not in graph._col(_SKILLS)
        assert skill_blobs.puts == 0

    def test_a_changed_upload_is_refused_and_nothing_is_stored(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        digest = _preview_digest(_archive())
        resp = _upload_save(_client(graph), _archive(**{"notes2.md": b"one more"}), digest=digest)
        assert resp.status_code == 409
        assert f"{ORG}_deck" not in graph._col(_SKILLS)
        assert skill_blobs.puts == 0

    def test_a_replayed_save_is_409_and_leaves_the_skill_as_it_was(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        client, data = _client(graph), _archive()
        digest = _preview_digest(data)
        assert _upload_save(client, data, digest=digest).status_code == 201
        before, puts = dict(_doc(graph, "deck")), skill_blobs.puts
        again = _upload_save(client, data, digest=digest)
        assert again.status_code == 409
        assert _doc(graph, "deck") == before
        assert skill_blobs.puts == puts

    def test_storage_failing_midway_leaves_no_skill_and_a_retry_saves(
        self, graph: _LifecycleGraphProvider, failing_blobs: _FailingBlobs,
    ) -> None:
        client, data = _client(graph), _archive(**{"assets/a.md": b"a", "assets/b.md": b"b"})
        digest = _preview_digest(data)
        failing_blobs.fail_from = 3  # the third file
        down = _upload_save(client, data, digest=digest)
        assert (down.status_code, down.json()) == (503, {"detail": SKILL_FILES_UNAVAILABLE})
        assert f"{ORG}_deck" not in graph._col(_SKILLS)
        assert not graph._col("agentSkillVersions")

        failing_blobs.fail_from = 10**9
        again = _upload_save(client, data, digest=digest)
        assert again.status_code == 201, again.text
        assert len(_doc(graph, "deck")["resourcePaths"]) == 4

    def test_a_review_that_fails_after_the_skill_is_stored_still_answers_201(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        client, data = _client(graph), _archive()
        review = AsyncMock(side_effect=SkillResourcesUnavailable("a skill file could not be read from storage"))
        with patch("app.api.routes.skills._import_review", new=review):
            resp = _upload_save(client, data, digest=_preview_digest(data))
        assert resp.status_code == 201, resp.text
        assert resp.json()["review"] is None
        assert f"{ORG}_deck" in graph._col(_SKILLS)


# --- Scopes the service itself requires (AP-03) --------------------------------------------------------------


def _scope_check(path: str, method: str) -> Any:  # noqa: ANN401
    route = next(r for r in routes.router.routes if r.path == path and method in r.methods)
    checks = [d.call for d in route.dependant.dependencies if getattr(d.call, "__name__", "") == "_check_scopes"]
    assert len(checks) == 1, path
    return checks[0]


def _oauth_request(*scopes: str) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "asha", "orgId": ORG, "isOAuth": True, "oauthScopes": list(scopes)}
    return request


@pytest.mark.parametrize(
    ("path", "method", "scope", "other"),
    [
        ("/import/npm/save", "POST", "skill:write", "skill:read"),
        ("/import/url/save", "POST", "skill:write", "skill:read"),
        ("/import/upload/save", "POST", "skill:write", "skill:read"),
        ("/{name}/resource/file", "PUT", "skill:write", "skill:read"),
        ("/{name}/resource", "GET", "skill:read", "skill:write"),
    ],
)
async def test_each_file_route_requires_its_scope(path: str, method: str, scope: str, other: str) -> None:
    check = _scope_check(path, method)
    await check(_oauth_request(scope))
    with pytest.raises(AuthRejected) as refused:
        await check(_oauth_request(other))
    assert refused.value.status_code == 403


# --- Every refusal says why; warnings are kept with the file; no half-imports (WP5) ----------------------------


class _Verdicts:
    """A policy answering a `FileVerdict` by extension: `.bad` refused, `.warn` admitted with a warning."""

    def admits(self, path: str, data: bytes) -> FileVerdict:
        if path.endswith(".bad"):
            return FileVerdict(False, reason="an executable program")
        if path.endswith(".warn"):
            return FileVerdict(True, warning="contains macros")
        return FileVerdict(True)


_POLICY_AT = "app.services.skills.binary_resources.binary_resource_policy"
_BINARY = b"\xff\xfe\x00binary"


class TestReasonsAndWarnings:
    def test_without_a_policy_a_binary_file_is_refused_naming_it(self) -> None:
        with patch(_POLICY_AT, return_value=None):
            checked = check_file("assets/a.bin", _BINARY)
        assert checked.content is None
        assert checked.refusal == "assets/a.bin: Only text files can be added to a skill."

    def test_a_policy_answering_a_bool_still_works(self) -> None:
        with patch(_POLICY_AT, return_value=_AdmitsAll()):
            assert check_file("assets/a.bin", _BINARY) == CheckedFile(_BINARY)

    async def test_an_upload_refusal_names_the_file_and_says_why(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        with patch(_POLICY_AT, return_value=_Verdicts()), pytest.raises(HTTPException) as refused:
            await upload_resource(_req(graph, "asha"), "deck", path="assets/setup.bad", file=_file(_BINARY))
        assert (refused.value.status_code, refused.value.detail) == (
            415, {"message": "assets/setup.bad: an executable program", "path": "assets/setup.bad"},
        )
        assert skill_blobs.puts == 0

    async def test_a_warning_is_stored_with_the_file_and_listed_with_the_skill(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        asha = _req(graph, "asha")
        with patch(_POLICY_AT, return_value=_Verdicts()):
            resp = await upload_resource(asha, "deck", path="assets/deck.warn", file=_file(_BINARY))
            assert json.loads(resp.body) == {"status": "success", "warning": "contains macros"}
            # Another file written later keeps the first one's warning.
            await upload_resource(asha, "deck", path="assets/plain.bin", file=_file(_BINARY + b"2"))
        doc = _doc(graph, "deck")
        assert dict(zip(doc["resourcePaths"], doc["resourceWarnings"], strict=True)) == {
            "assets/deck.warn": "contains macros", "assets/plain.bin": "",
        }
        skill = json.loads((await routes.get_skill(asha, "deck")).body)
        assert skill["fileWarnings"] == {"assets/deck.warn": "contains macros"}

    async def test_the_same_bytes_at_another_path_get_that_path_s_own_warning(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        asha = _req(graph, "asha")
        with patch(_POLICY_AT, return_value=_Verdicts()):
            await upload_resource(asha, "deck", path="assets/deck.warn", file=_file(_BINARY))
            await upload_resource(asha, "deck", path="assets/copy.bin", file=_file(_BINARY))
        doc = _doc(graph, "deck")
        assert dict(zip(doc["resourcePaths"], doc["resourceWarnings"], strict=True)) == {
            "assets/deck.warn": "contains macros", "assets/copy.bin": "",
        }
        assert len(set(doc["resourceDocIds"])) == 1  # one blob for both

    async def test_an_upload_is_checked_once_and_stored_with_that_verdict(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        policy = MagicMock(wraps=_Verdicts())
        with patch(_POLICY_AT, return_value=policy):
            await upload_resource(_req(graph, "asha"), "deck", path="assets/deck.warn", file=_file(_BINARY))
        assert policy.admits.call_count == 1
        doc = _doc(graph, "deck")
        assert dict(zip(doc["resourcePaths"], doc["resourceWarnings"], strict=True)) == {
            "assets/deck.warn": "contains macros",
        }

    async def test_a_document_from_before_warnings_lists_none(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        await _personal_skill(graph)
        asha = _req(graph, "asha")
        with patch(_POLICY_AT, return_value=_Verdicts()):
            await upload_resource(asha, "deck", path="assets/deck.warn", file=_file(_BINARY))
        del _doc(graph, "deck")["resourceWarnings"]
        assert json.loads((await routes.get_skill(asha, "deck")).body)["fileWarnings"] == {}
        assert (await get_resource(asha, "deck", path="assets/deck.warn")).body == _BINARY


@pytest.mark.usefixtures("live")
class TestNoHalfImports:
    def _data(self) -> bytes:
        return _archive(**{"assets/setup.bad": _BINARY, "assets/deck.warn": _BINARY})

    def test_the_preview_lists_refused_and_warned_files(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        with patch(_POLICY_AT, return_value=_Verdicts()):
            resp = _client(graph).post(
                "/api/v1/skills/import/upload/preview", files={"file": ("deck.zip", self._data(), "application/zip")},
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["refused"] == [{"path": "assets/setup.bad", "reason": "assets/setup.bad: an executable program"}]
        assert body["skippedBinaryResources"] == ["assets/setup.bad"]
        warned = {f["path"]: f["warning"] for f in body["files"]}
        assert warned == {"assets/deck.warn": "contains macros", "notes.md": None, "scripts/run.py": None}

    def test_a_save_with_a_refused_file_stores_nothing_unless_confirmed(
        self, graph: _LifecycleGraphProvider, skill_blobs: InMemorySkillResourceBlobs,
    ) -> None:
        client, data = _client(graph), self._data()
        with patch(_POLICY_AT, return_value=_Verdicts()):
            digest = _preview_digest(data)
            refused = _upload_save(client, data, digest=digest)
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"]["refused"] == [
                {"path": "assets/setup.bad", "reason": "assets/setup.bad: an executable program"},
            ]
            assert "assets/setup.bad: an executable program" in refused.json()["detail"]["message"]
            assert f"{ORG}_deck" not in graph._col(_SKILLS)
            assert skill_blobs.puts == 0

            saved = _upload_save(client, data, digest=digest, acceptRefusals="true")
        assert saved.status_code == 201, saved.text
        doc = _doc(graph, "deck")
        assert sorted(doc["resourcePaths"]) == ["assets/deck.warn", "notes.md", "scripts/run.py"]
        assert dict(zip(doc["resourcePaths"], doc["resourceWarnings"], strict=True))["assets/deck.warn"] == (
            "contains macros"
        )

    def test_without_a_policy_a_binary_entry_is_refused_as_text_only(self) -> None:
        with patch(_POLICY_AT, return_value=None):
            preview = SkillPackageImporter().preview_upload("deck.zip", _archive(**{"assets/a.bin": _BINARY}))
        assert preview.refused == {"assets/a.bin": "assets/a.bin: Only text files can be added to a skill."}
        assert "assets/a.bin" not in preview.resources
