"""CPD-8 LW-1..LW-3: the legacy credential routes' writes through ``LegacyCredentialRecords``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from app.config.configuration_service import ConfigKeyNotDeletedError
from app.harness.credentials.bindings import BindingDocuments
from app.harness.credentials.legacy_records import LegacyCredentialRecords
from app.harness.credentials.sources import TOOLSET_KIND, ToolsetSecretSource
from app.harness.credentials.vault import VaultSecretStore
from app.utils.env_flags import CONTROL_PLANE_CREDENTIALS
from harness_core.credentials import CredentialRevoked, CredentialScope
from harness_core.testing.clock import ManualClock
from tests.unit.harness.credentials.binding_support import FakeBindingWriter
from tests.unit.harness.credentials.support import DictConfig

ORG = "org-1"
OLD = "/services/toolsets/ts-1/u1"
TOKEN = "xoxe.xoxp-1-" + "LegacySeamAccessToken0123456789ab"


def record(token: str = TOKEN, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"isAuthenticated": True, "authType": "API_TOKEN", "toolsetType": "slack", "auth": {"apiToken": token}, **extra}


def world() -> tuple[DictConfig, FakeBindingWriter, LegacyCredentialRecords, ToolsetSecretSource]:
    config = DictConfig({"/services/toolset-instances": [{"_id": "ts-1", "orgId": ORG, "toolsetType": "slack"}]})
    writer = FakeBindingWriter(config)

    async def node() -> FakeBindingWriter:
        return writer

    seam = LegacyCredentialRecords(config, node)  # type: ignore[arg-type]
    source = ToolsetSecretSource(config, BindingDocuments(VaultSecretStore(config, ManualClock())))
    return config, writer, seam, source


SCOPE = CredentialScope(TOOLSET_KIND, "ts-1/u1")


async def test_lw1_off_writes_and_deletes_the_old_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)
    config, writer, seam, _ = world()
    assert await seam.save("toolset", ORG, "ts-1", "u1", record()) is True
    assert config.values[OLD] == record() and writer.calls == []
    assert await seam.load("toolset", ORG, "ts-1", "u1") == record()
    await seam.remove("toolset", ORG, "ts-1", "u1")
    assert OLD not in config.values and writer.rows == {}


async def test_lw2_on_a_save_is_a_new_binding_version_and_the_old_path_is_not_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CONTROL_PLANE_CREDENTIALS, "true")
    config, writer, seam, source = world()
    config.values[OLD] = record("migrated-copy-token-0123456789ab")
    assert await seam.save("toolset", ORG, "ts-1", "u1", record(), user_id="u1")
    assert config.values[OLD] == record("migrated-copy-token-0123456789ab")
    row = writer.find(ORG, "ts-1", "user:u1")
    assert row is not None and writer.audited[-1] == (ORG, row["id"], "user:u1")
    found = await source.read(ORG, SCOPE)
    assert found is not None and found.material == record()
    assert await seam.load("toolset", ORG, "ts-1", "u1") == record()
    _ = await seam.save("toolset", ORG, "ts-1", "a7", record(agentKey="a7"))
    assert writer.find(ORG, "ts-1", "agent:a7") is not None


async def test_lw3_on_a_disconnect_revokes_and_no_reader_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CONTROL_PLANE_CREDENTIALS, "true")
    config, writer, seam, source = world()
    _ = await seam.save("toolset", ORG, "ts-1", "u1", record())
    config.values[OLD] = record("stale-old-path-token-0123456789")
    await seam.remove("toolset", ORG, "ts-1", "u1", user_id="u1")
    row = writer.find(ORG, "ts-1", "user:u1")
    assert row is not None and row["status"] == "revoked"
    assert OLD not in config.values
    with pytest.raises(CredentialRevoked):
        _ = await source.read(ORG, SCOPE)


async def test_lw2_on_a_narrowing_reaches_both_and_the_source_answers_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CONTROL_PLANE_CREDENTIALS, "true")
    config, _, seam, source = world()
    _ = await seam.save("toolset", ORG, "ts-1", "u1", record())
    withdrawn = {**record(), "isAuthenticated": False, "deauthReason": "admin_oauth_config_updated"}
    _ = await seam.save("toolset", ORG, "ts-1", "u1", withdrawn, narrowing=True)
    assert config.values[OLD] == withdrawn
    assert await source.read(ORG, SCOPE) is None


@dataclass
class KeepsKeys(DictConfig):
    """Answers every delete False and keeps the key; ``down``: the confirming read raises, as an unreachable store does."""

    down: bool = False

    async def delete_config(self, key: str) -> bool:
        return False

    async def get_config(self, key: str, default: Any = None, use_cache: bool = False, **kw: Any) -> Any:  # noqa: ANN401
        if self.down and kw.get("raise_on_error"):
            raise ConnectionError("store unreachable")
        return await super().get_config(key, default, use_cache)


def kept_world(config: KeepsKeys) -> tuple[FakeBindingWriter, LegacyCredentialRecords]:
    writer = FakeBindingWriter(config)

    async def node() -> FakeBindingWriter:
        return writer

    return writer, LegacyCredentialRecords(config, node)  # type: ignore[arg-type]


async def test_off_a_remove_the_store_refused_raises_and_the_record_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)
    config = KeepsKeys({OLD: record()})
    _, seam = kept_world(config)
    with pytest.raises(ConfigKeyNotDeletedError):
        await seam.remove("toolset", ORG, "ts-1", "u1")
    assert config.values[OLD] == record()


async def test_off_a_remove_over_an_unreachable_store_raises_its_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)
    _, seam = kept_world(KeepsKeys({OLD: record()}, down=True))
    with pytest.raises(ConnectionError):
        await seam.remove("toolset", ORG, "ts-1", "u1")


async def test_off_removing_a_record_that_is_not_there_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)
    _, seam = kept_world(KeepsKeys())
    await seam.remove("toolset", ORG, "ts-1", "u1")


async def test_on_a_remove_revokes_then_raises_when_the_old_record_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CONTROL_PLANE_CREDENTIALS, "true")
    config = KeepsKeys()
    writer, seam = kept_world(config)
    _ = await seam.save("toolset", ORG, "ts-1", "u1", record())
    config.values[OLD] = record("stale-old-path-token-0123456789")
    with pytest.raises(ConfigKeyNotDeletedError):
        await seam.remove("toolset", ORG, "ts-1", "u1", user_id="u1")
    row = writer.find(ORG, "ts-1", "user:u1")
    assert row is not None and row["status"] == "revoked"


async def test_revoke_instance_off_never_reaches_the_binder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)

    async def node() -> FakeBindingWriter:
        raise AssertionError("binder reached")

    await LegacyCredentialRecords(DictConfig({}), node).revoke_instance(ORG, "ts-1")  # type: ignore[arg-type]


async def test_revoke_instance_on_revokes_every_owner_of_that_instance_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CONTROL_PLANE_CREDENTIALS, "true")
    _, writer, seam, _ = world()
    bound = ((ORG, "ts-1", "u1"), (ORG, "ts-1", "_shared"), (ORG, "ts-2", "u1"), ("org-2", "ts-1", "u1"))
    for org, instance, owner in bound:
        assert await seam.save("toolset", org, instance, owner, record(), user_id="u1")
    assert await seam.save("toolset", ORG, "ts-1", "agent-1", record(agentKey="agent-1"))

    await seam.revoke_instance(ORG, "ts-1", user_id="admin-1")

    status = {(o, i, w): (writer.find(o, i, w) or {}).get("status") for o, i, w in (
        (ORG, "ts-1", "user:u1"), (ORG, "ts-1", "user:_shared"), (ORG, "ts-1", "agent:agent-1"),
        (ORG, "ts-2", "user:u1"), ("org-2", "ts-1", "user:u1"),
    )}
    assert status == {
        (ORG, "ts-1", "user:u1"): "revoked", (ORG, "ts-1", "user:_shared"): "revoked", (ORG, "ts-1", "agent:agent-1"): "revoked",
        (ORG, "ts-2", "user:u1"): "active", ("org-2", "ts-1", "user:u1"): "active",
    }


async def test_on_an_update_that_a_sign_in_overtook_leaves_the_sign_ins_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sign-in writes its tokens to the old path while an update built from the earlier record is in flight: the
    update reads again and builds on the sign-in's record, instead of a binding over it that readers trust."""
    monkeypatch.setenv(CONTROL_PLANE_CREDENTIALS, "true")
    config, _, seam, _ = world()
    config.values[OLD] = record("first-sign-in-token-0123456789ab", credentialVersion="a")
    seen: list[str | None] = []

    def change(current: Any) -> Any:  # noqa: ANN401
        seen.append(current.get("credentialVersion"))
        if len(seen) == 1:
            config.values[OLD] = record("second-sign-in-token-0123456789a", credentialVersion="b")
        return {**current, "isAuthenticated": True, "updatedAt": len(seen)}

    assert await seam.update("toolset", ORG, "ts-1", "u1", change)

    assert seen == ["a", "b"]
    stored = await seam.load("toolset", ORG, "ts-1", "u1")
    assert stored is not None
    assert stored["credentialVersion"] == "b"
    assert stored["auth"]["apiToken"] == "second-sign-in-token-0123456789a"


async def test_on_an_update_that_keeps_losing_raises_a_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config.configuration_service import ConfigConflict

    monkeypatch.setenv(CONTROL_PLANE_CREDENTIALS, "true")
    config, writer, seam, _ = world()
    config.values[OLD] = record(credentialVersion="0")
    count = 0

    def change(current: Any) -> Any:  # noqa: ANN401
        nonlocal count
        count += 1
        config.values[OLD] = record(credentialVersion=str(count))
        return {**current, "updatedAt": count}

    with pytest.raises(ConfigConflict):
        await seam.update("toolset", ORG, "ts-1", "u1", change)
    assert writer.find(ORG, "ts-1", "user:u1") is None
