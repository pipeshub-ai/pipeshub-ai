"""Tests for app.api.middlewares.request_context (the ASGI wiring).

These assert the entry point — not just sanitize_root_id() in isolation — so a
refactor that drops the sanitizer call or mis-wires the contextvar is caught.
"""

import pytest

from app.api.middlewares.request_context import RequestContextMiddleware
from app.core import org_context
from app.utils import request_context as rc


def _http_scope(headers=None):
    return {
        "type": "http",
        "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in (headers or [])],
    }


async def _noop_receive():
    return {"type": "http.request"}


async def _noop_send(_message):
    return None


async def _run(headers):
    """Drive the middleware and return the root_id bound while the app ran."""
    captured = {}

    async def app(scope, receive, send):
        ctx = rc.get_context()
        captured["root_id"] = ctx.root_id if ctx else None

    await RequestContextMiddleware(app)(_http_scope(headers), _noop_receive, _noop_send)
    return captured["root_id"]


class TestRequestContextMiddleware:
    @pytest.mark.asyncio
    async def test_forged_request_id_is_sanitized_in_context(self):
        # CR/LF + fake log line must be stripped before it ever reaches a log.
        root_id = await _run([("x-request-id", "abc\r\nFAKE 500 error")])
        assert root_id == "abcFAKE500error"
        assert "\r" not in root_id and "\n" not in root_id

    @pytest.mark.asyncio
    async def test_clean_request_id_is_preserved(self):
        root_id = await _run([("x-request-id", "6a3992e0a771842adbf1039f-ZgUvzvsipDj0C_kjKwhMj")])
        assert root_id == "6a3992e0a771842adbf1039f-ZgUvzvsipDj0C_kjKwhMj"

    @pytest.mark.asyncio
    async def test_oversized_request_id_is_capped(self):
        root_id = await _run([("x-request-id", "a" * 500)])
        assert root_id == "a" * rc._MAX_ROOT_ID_LEN

    @pytest.mark.asyncio
    async def test_missing_request_id_falls_back_to_anon_root(self):
        root_id = await _run([])
        assert root_id is not None and root_id != ""

    @pytest.mark.asyncio
    async def test_context_is_reset_after_request(self):
        await _run([("x-request-id", "clean-id")])
        assert rc.get_context() is None


class TestOrgOfAnEarlierRequest:
    """A server may start a request from the context of an earlier one, with that request's org still bound."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["http", "websocket"])
    async def test_a_request_starts_unbound_and_binds_its_own_org(self, kind: str) -> None:
        seen: list[str | None] = []

        async def app(scope: dict[str, object], receive: object, send: object) -> None:
            seen.append(org_context.bound_org_id())
            org_context.set_request_context(org_context.OrgContext("org-b", "user-b", "user", "jwt", "-"))
            seen.append(org_context.bound_org_id())

        with org_context.bind(org_context.OrgContext("org-a", "user-a", "user", "jwt", "-")):
            await RequestContextMiddleware(app)({"type": kind, "headers": []}, _noop_receive, _noop_send)
            assert org_context.bound_org_id() == "org-a"
        assert seen == [None, "org-b"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["http", "websocket"])
    async def test_a_request_leaves_the_trace_context_of_an_earlier_one_unchanged(self, kind: str) -> None:
        seen: list[tuple[str | None, str | None]] = []

        async def app(scope: dict[str, object], receive: object, send: object) -> None:
            before = rc.get_org_id()
            rc.set_context_org("org-b")  # as the auth layer does
            seen.append((before, rc.get_org_id()))

        earlier = rc.RequestContext(root_id="earlier", org_id="org-a")
        token = rc.bind_context(earlier)
        try:
            await RequestContextMiddleware(app)({"type": kind, "headers": []}, _noop_receive, _noop_send)
            assert rc.get_context() is earlier
        finally:
            rc.reset_context(token)
        assert seen == [(None, "org-b")]
        assert earlier.org_id == "org-a"

    @pytest.mark.asyncio
    async def test_the_org_a_request_bound_is_gone_after_it_even_when_it_fails(self) -> None:
        async def app(scope: dict[str, object], receive: object, send: object) -> None:
            org_context.set_request_context(org_context.OrgContext("org-b", "user-b", "user", "jwt", "-"))
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await RequestContextMiddleware(app)(_http_scope(), _noop_receive, _noop_send)
        assert org_context.peek() is None


class TestAdmittedInHeader:
    @pytest.mark.asyncio
    async def test_an_upstream_admission_is_bound_for_the_request_only(self) -> None:
        captured: dict[str, str | None] = {}

        async def app(scope: dict[str, object], receive: object, send: object) -> None:
            captured["admitted_in"] = rc.get_admitted_in()

        headers = [("x-pipeshub-admitted-in", "dom\r\n1")]
        await RequestContextMiddleware(app)(_http_scope(headers), _noop_receive, _noop_send)
        assert captured["admitted_in"] == "dom1"
        assert rc.get_admitted_in() is None
