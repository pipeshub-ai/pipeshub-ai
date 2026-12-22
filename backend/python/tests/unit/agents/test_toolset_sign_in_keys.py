"""Toolset sign-in keys are matched by the path they were written under, whether the store lists
them as written (``/services/...``) or inside a namespace (``{namespace}/services/...``)."""
from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from app.agents import toolset_store
from tests.unit.api.routes.mcp_route_fakes import FakeConfigService


class NamespacedConfigService(FakeConfigService):
    """Keeps every ``/``-rooted key under `namespace` and lists keys in that stored form; a listed key
    passed back is used as it is."""

    def __init__(self, namespace: str, data: dict[str, Any]) -> None:
        self.namespace = namespace
        super().__init__({self._stored(k): v for k, v in data.items()})

    def _stored(self, key: str) -> str:
        return f"{self.namespace}{key}" if key.startswith("/") else key

    async def get_config(self, key: str, default: Any = None, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return await super().get_config(self._stored(key), default, *args, **kwargs)

    async def set_config(self, key: str, value: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        return await super().set_config(self._stored(key), value, **kwargs)

    async def delete_config(self, key: str) -> bool:
        return await super().delete_config(self._stored(key))

    async def list_keys_in_directory(self, prefix: str) -> list[str]:
        return await super().list_keys_in_directory(self._stored(prefix))

    def has(self, key: str) -> bool:
        return self._stored(key) in self.data


NAMESPACES = ["", "space-1"]

SIGN_INS = {
    "/services/toolsets/inst-1/u-1": {"isAuthenticated": True},
    "/services/toolsets/inst-1/u-2": {"isAuthenticated": True},
    "/services/toolsets/inst-1/agent-1": {"isAuthenticated": True},
    # Not a sign-in of inst-1: nested under one, or another instance whose id starts the same.
    "/services/toolsets/inst-1/u-1/extra": {"x": 1},
    "/services/toolsets/inst-10/u-1": {"isAuthenticated": True},
    "/services/toolsets/inst-2/u-1": {"isAuthenticated": True},
}


def _store(namespace: str, data: dict[str, Any]) -> FakeConfigService:
    return NamespacedConfigService(namespace, data) if namespace else FakeConfigService(data)


def _has(store: FakeConfigService, key: str) -> bool:
    return store.has(key) if isinstance(store, NamespacedConfigService) else key in store.data


@pytest.fixture(autouse=True)
def _no_refresh_service() -> Any:  # noqa: ANN401 - fixture
    with patch.object(toolset_store, "_refresh_service", return_value=None):
        yield


@pytest.mark.parametrize("namespace", NAMESPACES)
async def test_an_instance_delete_removes_every_sign_in_to_it(namespace: str) -> None:
    store = _store(namespace, SIGN_INS)

    assert await toolset_store.delete_instance_credentials(store, {"_id": "inst-1", "orgId": "org-1"}) == 3

    for gone in ("/services/toolsets/inst-1/u-1", "/services/toolsets/inst-1/u-2", "/services/toolsets/inst-1/agent-1"):
        assert not _has(store, gone)
    for kept in ("/services/toolsets/inst-1/u-1/extra", "/services/toolsets/inst-10/u-1", "/services/toolsets/inst-2/u-1"):
        assert _has(store, kept)


@pytest.mark.parametrize("namespace", NAMESPACES)
def test_sign_in_owner_reads_both_forms(namespace: str) -> None:
    assert toolset_store.sign_in_owner(f"{namespace}/services/toolsets/inst-1/u-1") == ("inst-1", "u-1")
    assert toolset_store.sign_in_owner(f"{namespace}/services/toolsets/inst-1/u-1/extra") is None
    assert toolset_store.sign_in_owner(f"{namespace}/services/toolset-tool-rules/inst-1") is None


@pytest.mark.parametrize("namespace", NAMESPACES)
async def test_an_owner_delete_removes_their_sign_ins_on_every_instance(namespace: str) -> None:
    store = _store(namespace, SIGN_INS)

    assert await toolset_store.delete_owner_credentials(store, "u-1") == 3

    for gone in ("/services/toolsets/inst-1/u-1", "/services/toolsets/inst-10/u-1", "/services/toolsets/inst-2/u-1"):
        assert not _has(store, gone)
    for kept in ("/services/toolsets/inst-1/u-2", "/services/toolsets/inst-1/u-1/extra"):
        assert _has(store, kept)


@pytest.mark.parametrize("namespace", NAMESPACES)
async def test_a_user_erasure_finds_their_keys(namespace: str) -> None:
    store = _store(namespace, {
        "/services/toolset-instances": [{"_id": "org-jira", "orgId": "org-1", "toolsetType": "jira"}],
        "/services/toolset-user-instances/org-1/u-1/mine": {
            "_id": "mine", "orgId": "org-1", "createdBy": "u-1", "scope": "personal",
        },
        "/services/toolset-personal-owners/mine": {"orgId": "org-1", "userId": "u-1"},
        "/services/toolset-tool-rules/mine": {"tools": {}},
        "/services/toolsets/mine/u-1": {"isAuthenticated": True},
        "/services/toolsets/org-jira/u-1": {"isAuthenticated": True},
        "/services/toolsets/org-jira/u-2": {"isAuthenticated": True},
    })

    assert await toolset_store.erase_user_toolset_data(store, "org-1", "u-1") == {"toolsetInstances": 1}

    for gone in (
        "/services/toolset-user-instances/org-1/u-1/mine",
        "/services/toolset-personal-owners/mine",
        "/services/toolset-tool-rules/mine",
        "/services/toolsets/mine/u-1",
        "/services/toolsets/org-jira/u-1",
    ):
        assert not _has(store, gone)
    assert _has(store, "/services/toolsets/org-jira/u-2")
