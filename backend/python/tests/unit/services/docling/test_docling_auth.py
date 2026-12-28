"""Docling's /parse-pdf admits only the parsing service token, checked before any parse work; /health stays open.

Real signed JWTs through the real auth dependencies on the real Docling app (no decode mocks).
"""
import logging
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from fastapi.testclient import TestClient

import app.services.docling.docling_service as mod
from app.api.middlewares import auth as auth_module
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.config.constants.service import TokenScopes
from app.core.org_context import for_org
from app.services.docling.client import DoclingClient, DoclingNotServing

JWT_SECRET = "session-secret-for-tests"
SCOPED_SECRET = "scoped-secret-for-tests"
PDF = {"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}


class _ConfigService:
    async def get_config(self, key, **kwargs) -> dict[str, object]:
        if key == auth_module.REPLAY_STATE_KEY:
            return {"state": "done", "at": 1, "instance": "node-1"}
        return {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}


def _sign(claims: dict, secret: str = SCOPED_SECRET) -> str:
    now = int(time.time())
    return jwt.encode({"iat": now, "sst": now * 1000, "exp": now + 600, **claims}, secret, algorithm="HS256")


@pytest.fixture
def parse_spy(monkeypatch: pytest.MonkeyPatch) -> Iterator[AsyncMock]:
    """The real Docling app wired to a fake container; the parse itself is a spy. Both are put back afterwards."""
    svc = mod.DoclingService()
    doc = MagicMock()
    doc.model_dump_json.return_value = '{"pages": []}'
    svc.parse_pdf_only = AsyncMock(return_value=doc)
    monkeypatch.setattr(mod, "docling_service", svc)
    container = SimpleNamespace(logger=lambda: logging.getLogger("test-docling-auth"), config_service=_ConfigService)
    monkeypatch.setattr(mod.app, "container", container, raising=False)
    auth_module._session_checks.clear()
    with patch(
        "app.api.middlewares.auth.fetch_caller_role",
        new_callable=AsyncMock,
        return_value=CallerRole(CallerRoleStatus.VALID, "member"),
    ):
        yield svc.parse_pdf_only
    auth_module._session_checks.clear()


def _post(token: str | None) -> int:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(mod.app).post("/parse-pdf", files=PDF, data={"record_name": "a.pdf"}, headers=headers).status_code


# Signed when the test runs, not at collection: a token minted at collection can expire before a long suite reaches it.
@pytest.mark.parametrize(
    ("claims", "secret", "status"),
    [
        (None, None, 401),
        ({"scopes": [TokenScopes.DOCUMENT_PARSE.value]}, "a-secret-no-service-knows", 401),
        ({"scopes": [TokenScopes.STORAGE_TOKEN.value], "orgId": "org-1"}, SCOPED_SECRET, 401),  # no service takes it
        ({"scopes": [TokenScopes.DOCUMENT_CLASSIFY.value], "orgId": "org-1"}, SCOPED_SECRET, 403),  # another service's
        ({"userId": "user-1", "orgId": "org-1", "role": "member"}, JWT_SECRET, 403),  # a person's session
    ],
    ids=["no-token", "forged", "unaccepted-scope", "other-service-scope", "user-session"],
)
def test_refused_before_any_parse(parse_spy, claims, secret, status) -> None:
    assert _post(_sign(claims, secret) if claims is not None else None) == status
    parse_spy.assert_not_awaited()


@pytest.mark.parametrize("claims", [{"orgId": "org-1"}, {}], ids=["with-org", "without-org"])
def test_the_parse_token_is_admitted(parse_spy, claims) -> None:
    assert _post(_sign({"scopes": [TokenScopes.DOCUMENT_PARSE.value], **claims})) == 200
    parse_spy.assert_awaited_once()


def test_health_needs_no_token(parse_spy) -> None:
    assert TestClient(mod.app).get("/health").status_code == 200


@pytest.mark.asyncio
async def test_client_sends_the_parse_token_for_the_bound_org() -> None:
    client = DoclingClient(service_url="http://docling:8081", config_service=_ConfigService())
    with patch.object(client, "_post_multipart", new=AsyncMock()) as post, for_org("org-7", job="test"):
        await client._call_parse_pdf("a.pdf", b"%PDF-1.4", {"record_name": "a.pdf"})
    assert client._service_scope is TokenScopes.DOCUMENT_PARSE
    assert post.await_args.kwargs["org_id"] == "org-7"


class _NoSecrets:
    async def get_config(self, key, **kwargs) -> None:
        return None


@pytest.mark.asyncio
async def test_a_token_that_cannot_be_minted_is_docling_not_serving_and_sends_nothing() -> None:
    client = DoclingClient(service_url="http://docling:8081", config_service=_NoSecrets(), max_retries=1)
    sent = MagicMock()
    with patch.object(client, "_make_client", sent), pytest.raises(DoclingNotServing) as raised:
        await client.parse_pdf("a.pdf", b"%PDF-1.4")
    sent.assert_not_called()
    assert isinstance(raised.value.__cause__.__cause__, ValueError)  # generate_jwt's, kept as the cause


# --- /table-structure: the same token as /parse-pdf, checked before the form is read -------------------------------------


@pytest.fixture
def table_spy(parse_spy, monkeypatch: pytest.MonkeyPatch) -> Iterator[AsyncMock]:
    """The real route with the model run replaced by a spy."""
    monkeypatch.setenv("PDF_DOCLING_TABLE_MODE", "accurate")
    run = AsyncMock(return_value=([], None))
    monkeypatch.setattr(mod.table_model, "run_tables", run)
    yield run


def _post_table(token: str | None, form_reads: list[int]) -> int:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    real_form = mod.Request.form

    def counting_form(self, *a, **k):  # noqa: ANN202
        form_reads.append(1)
        return real_form(self, *a, **k)

    with patch.object(mod.Request, "form", counting_form):
        return TestClient(mod.app).post(
            "/table-structure", data={"meta": '{"v": 1, "tables": []}'}, headers=headers
        ).status_code


@pytest.mark.parametrize(
    ("claims", "secret", "status"),
    [
        (None, None, 401),
        ({"scopes": [TokenScopes.DOCUMENT_PARSE.value]}, "a-secret-no-service-knows", 401),
        ({"scopes": [TokenScopes.DOCUMENT_CLASSIFY.value], "orgId": "org-1"}, SCOPED_SECRET, 403),
        ({"userId": "user-1", "orgId": "org-1", "role": "member"}, JWT_SECRET, 403),
    ],
    ids=["no-token", "forged", "other-service-scope", "user-session"],
)
def test_table_structure_refuses_before_reading_the_form(table_spy, claims, secret, status) -> None:
    reads: list[int] = []
    assert _post_table(_sign(claims, secret) if claims is not None else None, reads) == status
    assert reads == []
    table_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_token_the_table_clients_mint_is_admitted(table_spy) -> None:
    from app.modules.parsers.pdf.table_hybrid_client import table_structure_token

    with for_org("org-7", job="test"):
        token = await table_structure_token(_ConfigService())
    claims = jwt.decode(token, SCOPED_SECRET, algorithms=["HS256"])
    assert claims["scopes"] == [TokenScopes.DOCUMENT_PARSE.value] and claims["orgId"] == "org-7"
    reads: list[int] = []
    # past the auth check: the route reads the form and judges the (empty) request itself
    assert _post_table(token, reads) not in (401, 403)
    assert reads == [1]


def _bearer_spy() -> tuple[list[str | None], object]:
    import httpx

    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"tables": []})

    return seen, handler


@pytest.mark.asyncio
async def test_the_shadow_client_sends_the_bearer() -> None:
    import httpx

    from app.modules.parsers.pdf.table_hybrid_client import TableStructureClient

    seen, handler = _bearer_spy()
    client = TableStructureClient("http://svc", httpx.MockTransport(handler))
    out = await client.post_batch({"v": 1, "tables": []}, {}, deadline_ms=1000, timeout_s=1.0, token="tok-1")
    assert out.kind == "ok" and seen == ["Bearer tok-1"]


def test_the_emit_client_sends_the_bearer_of_its_cfg() -> None:
    import httpx

    from app.modules.parsers.pdf import table_hybrid_emit
    from app.modules.parsers.pdf.table_hybrid_sync_client import SyncTableClient

    cfg = table_hybrid_emit.make_cfg("rec-1", "req-1", "http://svc", record_timeout_s=3600.0, token="tok-2")
    assert "tok-2" not in repr(cfg)  # the cfg is logged in places; its token never is
    seen, handler = _bearer_spy()
    out = SyncTableClient(cfg.base_url, httpx.MockTransport(handler), token=cfg.token).post_batch(
        {"v": 1, "tables": []}, {}, deadline_ms=1000, timeout_s=1.0
    )
    assert out.kind == "ok" and seen == ["Bearer tok-2"]
    emitter = table_hybrid_emit.TableEmitter(cfg, "/nonexistent.pdf")
    assert emitter._client._token == "tok-2"
