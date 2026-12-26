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


def _post_tables(token: str | None) -> int:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(mod.app).post("/table-structure", data={"meta": "{}"}, headers=headers).status_code


@pytest.fixture
def body_spy(parse_spy, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Whether the table route got as far as reading the multipart body."""
    spy = MagicMock(wraps=mod._table_body_limited)
    monkeypatch.setattr(mod, "_table_body_limited", spy)
    return spy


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
def test_table_structure_is_refused_before_the_body_is_read(body_spy, claims, secret, status) -> None:
    assert _post_tables(_sign(claims, secret) if claims is not None else None) == status
    body_spy.assert_not_called()


@pytest.mark.parametrize("claims", [{"orgId": "org-1"}, {}], ids=["with-org", "without-org"])
def test_table_structure_admits_the_parse_token(body_spy, monkeypatch: pytest.MonkeyPatch, claims) -> None:
    monkeypatch.setenv("PDF_DOCLING_TABLE_MODE", "accurate")
    # Past auth, the empty form is the request's own fault, not the caller's identity.
    assert _post_tables(_sign({"scopes": [TokenScopes.DOCUMENT_PARSE.value], **claims})) == 422
    body_spy.assert_called_once()
