# ruff: noqa: ANN401
# Test doubles take and return whatever the code under test passes them.
# Test doubles take and return whatever the code under test passes them.

"""A paid-call endpoint world for tests: the real ASGI app over fakeredis, reachable through ``RemotePaidCalls``."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import fakeredis
import httpx
import jwt

from app.services.paid_calls.admission import BytesAdmission
from app.services.paid_calls.app import build_app
from app.services.paid_calls.caps import AiMode, Caps, OcrPlan, OcrRoute, TablesPlan
from app.services.paid_calls.ceilings import MemoryCounters, SpendCeilings
from app.services.paid_calls.endpoint import EndpointDeps
from app.services.paid_calls.interface import GrantContext, VlmMarkdown
from app.services.paid_calls.remote import RemotePaidCalls
from app.services.paid_calls.run_state import RunStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

SECRET = "t" * 40


class FakeConfig:
    """A configuration service that holds nothing (the endpoint's scope and cache read nothing in these tests)."""

    async def get_config(self, *_args, **_kwargs) -> Any:
        return None

    def __getattr__(self, name) -> Any:
        raise AttributeError(name)


def caps(route: OcrRoute = OcrRoute.VLM, mode: AiMode = AiMode.CLOUD, tables: TablesPlan = TablesPlan.ALLOWED) -> Caps:
    return Caps(mode, OcrPlan(route, "test"), tables, "digest")


def grant_token(*, org="org1", rec="rec1", rev="rev1", jti="jti1", plan: Caps | None = None, ttl=600, **extra) -> str:
    claims = {
        "orgId": org, "scopes": ["document:parse"], "rec": rec, "rev": rev, "jti": jti,
        "exp": datetime.now(timezone.utc) + timedelta(seconds=ttl), **extra,
    }
    if plan is not None:
        claims["caps"] = plan.to_claim()
    return jwt.encode(claims, SECRET, algorithm="HS256")


def grant_context(
    token: str | None = None, *, plan: Caps | None = None, org="org1", rec="rec1", rev="rev1", jti="jti1", **fields,
) -> GrantContext:
    plan = plan or caps()
    return GrantContext(
        token=token or grant_token(org=org, rec=rec, rev=rev, jti=jti, plan=plan), org_id=org, record_id=rec,
        content_rev=rev, jti=jti, caps=plan, **fields,
    )


@dataclass
class PageReaderSpy:
    """Stands in for core's VLM reader. Each call that is not a cache hit spends a provider call (``charge``)."""

    calls: list[dict] = field(default_factory=list)
    hits: set[int] = field(default_factory=set)
    truncated_first: bool = False
    gate: Callable[[], Awaitable[None]] | None = None

    async def __call__(self, config_service, logger, *, org_id, image, media_type, page, charge) -> Any:
        self.calls.append({"org_id": org_id, "image": image, "media_type": media_type, "page": page})
        if self.gate is not None:
            await self.gate()
        if page.page_number not in self.hits and charge is not None:
            await charge(page.page_number)
        if self.truncated_first and page.attempt == 0:
            return VlmMarkdown(page.page_number, "cut", truncated=True, resend_possible=True)
        return VlmMarkdown(page.page_number, f"md-{page.page_number}-{page.attempt}", resend_possible=True)


@dataclass
class World:
    app: object
    deps: EndpointDeps
    redis: object
    reader: PageReaderSpy
    plan: dict


def make_world(
    *, plan: Caps | None = None, max_pages: int = 3, limit: int = 1 << 30, redis=None, reader: PageReaderSpy | None = None,
    table_model: Callable[..., Awaitable[Any]] | None = None, counters: MemoryCounters | None = None,
) -> World:
    redis = redis or fakeredis.FakeAsyncRedis()
    reader = reader or PageReaderSpy()
    holder = {"plan": plan or caps()}

    async def plan_for_org(_org: str) -> Caps:
        return holder["plan"]

    async def secret() -> str:
        return SECRET

    deps = EndpointDeps(
        config_service=FakeConfig(), run_store=RunStore(lambda: redis, lambda k: f"t:{k}"),
        ceilings=SpendCeilings(counters or MemoryCounters(), max_pages=lambda: max_pages), admission=BytesAdmission(limit),
        plan_for_org=plan_for_org, secret=secret, page_reader=reader, log=logging.getLogger("test"),
        **({"table_model": table_model} if table_model is not None else {}),
    )
    return World(build_app(deps), deps, redis, reader, holder)


class Fabric(httpx.AsyncBaseTransport):
    """Routes ``http://<host>`` to an ASGI app, or fails like a pod whose endpoint is not listening."""

    def __init__(self, hosts: dict[str, object]) -> None:
        self.hosts = hosts
        self.refused: list[str] = []
        self._asgi = {h: httpx.ASGITransport(app=a) for h, a in hosts.items() if a is not None}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host not in self._asgi:
            self.refused.append(host)
            raise httpx.ConnectError("connection refused", request=request)
        return await self._asgi[host].handle_async_request(request)


def remote_for(fabric: Fabric, *, addresses: Callable[[], list[str]] | None = None, **kwargs) -> RemotePaidCalls:
    hosts = list(fabric.hosts)

    async def base_urls() -> list[str]:
        return [f"http://{h}" for h in (addresses() if addresses else hosts)]

    async def no_sleep(_s: float) -> None:
        await asyncio.sleep(0.005)          # the backoff is shortened, but it still yields to the other tasks

    return RemotePaidCalls(base_urls=base_urls, client=httpx.AsyncClient(transport=fabric), sleep=no_sleep, **kwargs)
