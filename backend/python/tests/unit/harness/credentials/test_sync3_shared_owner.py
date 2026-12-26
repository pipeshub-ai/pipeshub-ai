"""SYNC3: main's shared admin MCP credential slot (`_shared`, #4003) under CPD-8 bindings.

A shared credential migrated before main's slot is bound under its creator. With CONTROL_PLANE_CREDENTIALS
on, legacy and durable readers both resolve the binding's current material where it is (not the frozen old
record), a read never moves it, and an admin's disconnect leaves nothing for either to find.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from app.agents.credential_target import FINGERPRINT_FIELD
from app.agents.mcp import service as mcp_service
from app.api.routes import mcp_servers as mcp_routes
from app.harness.credentials import legacy_records as legacy_records_module
from app.harness.credentials.bindings import BindingDocuments
from app.harness.credentials.legacy_records import LegacyCredentialRecords
from app.harness.credentials.sources import MCP_KIND, McpSecretSource
from app.harness.credentials.vault import VaultSecretStore
from app.utils.env_flags import CONTROL_PLANE_CREDENTIALS
from harness_core.credentials import CredentialRevoked, CredentialScope
from harness_core.testing.clock import ManualClock
from tests.unit.harness.credentials.binding_support import FakeBindingWriter
from tests.unit.harness.credentials.support import DictConfig

ORG, CREATOR, CALLER = "org-1", "admin-1", "user-9"
CREATOR_PATH = "/services/mcp/credentials/mcp-1/admin-1"
SHARED_PATH = "/services/mcp/credentials/mcp-1/_shared"
FROZEN = {"isAuthenticated": True, "apiToken": "frozen-old-record-token-0123456789"}
CURRENT = {"isAuthenticated": True, "apiToken": "rotated-binding-token-0123456789ab"}
INSTANCE = {"_id": "mcp-1", "orgId": ORG, "authMode": "api_token", "useAdminAuth": True, "createdBy": CREATOR}


def world(monkeypatch: pytest.MonkeyPatch) -> tuple[DictConfig, FakeBindingWriter, LegacyCredentialRecords]:
    config = DictConfig({CREATOR_PATH: dict(FROZEN)})
    writer = FakeBindingWriter(config)

    async def node() -> FakeBindingWriter:
        return writer

    seam = LegacyCredentialRecords(config, node)  # type: ignore[arg-type]
    monkeypatch.setattr(legacy_records_module, "legacy_records", lambda _config: seam)
    monkeypatch.setattr(mcp_routes, "legacy_records", lambda _config: seam)
    monkeypatch.setattr(mcp_routes, "current_org_id", lambda: ORG)
    return config, writer, seam


def _unstamped(record: dict[str, Any]) -> dict[str, Any]:
    """The record without the stamp of the target it was obtained for (credential_target.py)."""
    return {k: v for k, v in record.items() if k != FINGERPRINT_FIELD}


async def durable(config: DictConfig) -> Any:  # noqa: ANN401
    async def resolved(*_: object) -> dict[str, Any]:
        return dict(INSTANCE)

    source = McpSecretSource(config, BindingDocuments(VaultSecretStore(config, ManualClock())))
    with patch("app.edition_config.get_mcp_instance_resolved", new=resolved):
        try:
            found = await source.read(ORG, CredentialScope(MCP_KIND, f"mcp-1/{CALLER}"))
        except CredentialRevoked:
            return None
    return found.material if found is not None else None


async def migrated_creator_binding(monkeypatch: pytest.MonkeyPatch) -> tuple[DictConfig, FakeBindingWriter, LegacyCredentialRecords]:
    monkeypatch.setenv(CONTROL_PLANE_CREDENTIALS, "true")
    config, writer, seam = world(monkeypatch)
    # CPD-8's migration bound the creator's record; a later rotation went to the binding only.
    assert await seam.save("mcp", ORG, "mcp-1", CREATOR, dict(CURRENT), user_id=CREATOR)
    assert config.values[CREATOR_PATH] == FROZEN
    return config, writer, seam


async def test_sync3_s1_on_legacy_and_durable_resolve_the_bindings_current_material(monkeypatch: pytest.MonkeyPatch) -> None:
    config, writer, _ = await migrated_creator_binding(monkeypatch)

    assert await mcp_service.resolve_effective_user_auth(dict(INSTANCE), CALLER, config) == CURRENT
    assert await durable(config) == CURRENT
    # Read where it is: nothing moved, so a read racing a disconnect has nothing to write back.
    creator = writer.find(ORG, "mcp-1", f"user:{CREATOR}")
    assert creator is not None and creator["status"] == "active"
    assert writer.find(ORG, "mcp-1", "user:_shared") is None
    assert SHARED_PATH not in config.values and config.values[CREATOR_PATH] == FROZEN


async def disconnect(config: DictConfig, seam: LegacyCredentialRecords) -> None:
    """The disconnect route: clear the old copy (`_shared_aware_credential_path`), then the slot."""
    path = await mcp_routes._shared_aware_credential_path(dict(INSTANCE), CREATOR, config)
    assert path == SHARED_PATH
    await seam.remove("mcp", ORG, "mcp-1", mcp_service.SHARED_CREDENTIAL_OWNER, user_id=CREATOR)


@pytest.mark.parametrize("read_first", [True, False])
async def test_sync3_s2_on_an_admin_disconnect_leaves_nothing_to_resolve(
    monkeypatch: pytest.MonkeyPatch, read_first: bool,
) -> None:
    config, _, seam = await migrated_creator_binding(monkeypatch)
    if read_first:
        assert await mcp_service.resolve_effective_user_auth(dict(INSTANCE), CALLER, config) == CURRENT
    await disconnect(config, seam)

    assert await mcp_service.resolve_effective_user_auth(dict(INSTANCE), CALLER, config) is None
    assert await durable(config) is None
    assert CREATOR_PATH not in config.values and SHARED_PATH not in config.values


async def test_sync3_s3_off_the_old_record_is_read_where_it_is_and_a_disconnect_removes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)
    config, writer, seam = world(monkeypatch)
    assert await mcp_service.resolve_effective_user_auth(dict(INSTANCE), CALLER, config) == FROZEN
    assert await durable(config) == FROZEN
    assert SHARED_PATH not in config.values and config.values[CREATOR_PATH] == FROZEN
    assert writer.calls == []

    await disconnect(config, seam)
    assert await mcp_service.resolve_effective_user_auth(dict(INSTANCE), CALLER, config) is None
    assert await durable(config) is None


@pytest.mark.parametrize("switch_on", [True, False])
async def test_sync3_s4_a_disconnect_that_cannot_remove_the_old_copy_fails(
    monkeypatch: pytest.MonkeyPatch, switch_on: bool,
) -> None:
    if switch_on:
        config, _, seam = await migrated_creator_binding(monkeypatch)
    else:
        monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)
        config, _, seam = world(monkeypatch)

    async def refused(*_: object, **__: object) -> None:
        raise RuntimeError("store kept the record")

    monkeypatch.setattr(seam, "remove", refused)
    with pytest.raises(RuntimeError):
        _ = await mcp_routes._shared_aware_credential_path(dict(INSTANCE), CREATOR, config)
    assert await mcp_service.resolve_effective_user_auth(dict(INSTANCE), CALLER, config) is not None


async def test_sync3_s5_a_retry_after_a_partial_disconnect_still_removes_the_old_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _, seam = await migrated_creator_binding(monkeypatch)
    real_delete = legacy_records_module.delete_config_or_raise
    failures = [RuntimeError("store kept the record")]

    async def delete_once_refused(config_service: Any, key: str) -> None:  # noqa: ANN401
        if failures:
            raise failures.pop()
        await real_delete(config_service, key)

    monkeypatch.setattr(legacy_records_module, "delete_config_or_raise", delete_once_refused)
    with pytest.raises(RuntimeError):
        await disconnect(config, seam)
    # The binding is revoked, so a read finds nothing, but the raw copy is still stored.
    assert await mcp_service.resolve_effective_user_auth(dict(INSTANCE), CALLER, config) is None
    assert CREATOR_PATH in config.values

    await disconnect(config, seam)

    assert CREATOR_PATH not in config.values
    monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS)
    assert await mcp_service.resolve_effective_user_auth(dict(INSTANCE), CALLER, config) is None
