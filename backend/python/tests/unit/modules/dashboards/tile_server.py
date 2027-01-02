"""The real tile routes over the drawn worlds and the five people of ``at_random``, on a port of this machine, for the Node API's
test of shared dashboards (tests/modules/dashboards/shared-numbers.tiles.itest.ts), which starts it.

``GET /world?seed=N`` makes a world and answers with a dashboard drawn over it and the keys each person is not shown. Every record a
person cannot open holds a canary in the store that answers them. Who asks is in the bearer token, unchecked."""

from __future__ import annotations

import asyncio
import base64
import json
import random
import sys
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

import pytest
import uvicorn

from tests.support.bound_org import bound_like_auth
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import FIVE, dashboard, five_people
from tests.unit.modules.dashboards.test_noninterference import _not_shown
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def _claims(scope: dict[str, Any]) -> dict[str, Any]:
    token = dict(scope["headers"]).get(b"authorization", b"").decode().removeprefix("Bearer ")
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def _app(leases: served.Leases) -> Callable[..., Awaitable[None]]:
    services: dict[str, Any] = {}

    def world(seed: int) -> dict[str, Any]:
        records = w.generate_work(seed)
        leases.held.clear()
        for who in FIVE:
            service = Service(served.Store(w.with_canaries(records, who)), settings=served.config(include_demo=True, asker=who))
            service.app.user_middleware.clear()  # who asks is in the token here
            services[who] = service.app
        return {"data": dashboard(random.Random(seed), records), "people": list(FIVE), "org": w.ORG, "canary": w.SENTINEL,
                "notShown": {who: [list(key) for key in _not_shown(records, who)] for who in FIVE}}

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:  # noqa: ANN401
        if scope["type"] != "http":
            return
        if scope["path"] == "/world":
            body = json.dumps(world(int(parse_qs(scope["query_string"].decode())["seed"][0]))).encode()
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": body})
            return
        claims = _claims(scope)
        scope.setdefault("state", {})["user"] = claims
        with bound_like_auth(claims):
            await services[claims["userId"]](scope, receive, send)

    return app


async def main() -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(served, "virtual_loop_time", lambda *_: None)  # a socket needs the real clock
        five_people(patch)
        with web(patch) as leases:
            server = uvicorn.Server(uvicorn.Config(_app(leases), host="127.0.0.1", port=0, log_level="warning"))
            serving = asyncio.create_task(server.serve())
            while not server.started and not serving.done():  # noqa: ASYNC110 - uvicorn has no event for it
                await asyncio.sleep(0.05)
            if server.started:
                sys.stdout.write(f"port {server.servers[0].sockets[0].getsockname()[1]}\n")
                sys.stdout.flush()
            await serving


if __name__ == "__main__":
    asyncio.run(main())
