"""An edit refused because the stored record changed since it was read (409) leaves nothing else changed: it is refused
before the credential purge, and the purge runs before the guarded save, so a failed purge saves nothing."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.agents.mcp.models import MCPAuthMode, MCPServerInstanceConfig, MCPTransport
from app.api.routes import mcp_servers
from app.api.routes.mcp_servers import update_instance
from tests.support.bound_org import bind_test_org
from tests.unit.api.routes.mcp_route_fakes import FakeConfigService, route_request

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

PATH = "/services/mcp/instances/inst-1"
CREDENTIAL = "/services/mcp/credentials/inst-1/admin-a"
INSTANCE = {
    "_id": "inst-1",
    "orgId": "org-1",
    "createdBy": "admin-1",
    "name": "Docs",
    "typeId": None,
    "isCustom": True,
    "transport": "streamable_http",
    "url": "https://mcp.example.com/mcp",
    "authMode": "api_token",
    "useAdminAuth": True,
    "createdAt": 1,
    "updatedAt": 1,
}


@pytest.fixture(autouse=True)
def _org() -> Any:  # noqa: ANN401
    yield from bind_test_org()


@pytest.fixture(autouse=True)
def _caller_is_admin() -> Iterator[None]:
    with patch.object(
        mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=True)
    ):
        yield


def _payload(**fields: Any) -> MCPServerInstanceConfig:  # noqa: ANN401
    return MCPServerInstanceConfig(
        name="Docs",
        transport=MCPTransport.STREAMABLE_HTTP,
        auth_mode=MCPAuthMode.API_TOKEN,
        use_admin_auth=True,
        url=fields.pop("url", "https://mcp.example.com/mcp"),
        **fields,
    )


def _changed_after_it_was_read(store: FakeConfigService, change: dict[str, Any]) -> AbstractContextManager[object]:
    """Another admin saves the instance between this admin's read and write."""
    real = mcp_servers._get_org_instance

    async def read(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        found = copy.deepcopy(await real(*args, **kwargs))
        store.data[PATH] = {**store.data[PATH], **change}
        return found

    return patch.object(mcp_servers, "_get_org_instance", new=read)


async def test_a_refused_edit_leaves_the_credentials_alone() -> None:
    store = FakeConfigService(
        {PATH: dict(INSTANCE), CREDENTIAL: {"credentials": {"apiToken": "t"}}}
    )
    with _changed_after_it_was_read(
        store, {"description": "someone else", "updatedAt": 2}
    ):
        with pytest.raises(HTTPException) as refused:
            await update_instance(
                route_request(store),
                "inst-1",
                _payload(url="https://moved.example.com/mcp"),
            )
    assert refused.value.status_code == 409
    assert store.data[CREDENTIAL] == {"credentials": {"apiToken": "t"}}
    assert store.data[PATH]["url"] == "https://mcp.example.com/mcp"


async def test_an_edit_in_the_same_millisecond_as_the_stored_save_is_refused() -> None:
    store = FakeConfigService({PATH: dict(INSTANCE)})
    with _changed_after_it_was_read(
        store, {"description": "someone else"}
    ):  # updatedAt unchanged
        with pytest.raises(HTTPException) as refused:
            await update_instance(
                route_request(store), "inst-1", _payload(description="mine")
            )
    assert refused.value.status_code == 409
    assert store.data[PATH]["description"] == "someone else"


async def test_an_edit_that_lands_purges_the_credentials_before_the_save() -> None:
    store = FakeConfigService(
        {PATH: dict(INSTANCE), CREDENTIAL: {"credentials": {"apiToken": "t"}}}
    )
    order: list[str] = []
    real_save = mcp_servers._save_record

    async def save(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        order.append("save")
        return await real_save(*a, **k)

    async def purge(*_a: object, **_k: object) -> None:
        order.append("purge")

    with (
        patch.object(mcp_servers, "_save_record", new=save),
        patch.object(mcp_servers, "_purge_instance_credentials", new=purge),
    ):
        result = await update_instance(
            route_request(store),
            "inst-1",
            _payload(url="https://moved.example.com/mcp"),
        )
    assert order == ["purge", "save"] and result["credentialsReset"] is True
