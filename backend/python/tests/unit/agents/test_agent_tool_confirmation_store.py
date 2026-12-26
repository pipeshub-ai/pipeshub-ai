"""An agent's tool confirmation through the real configuration service: a later confirmation replaces an earlier one.

The confirmation key is secret-bearing, and the real ``set_config`` only creates such a key. A fake that overwrites
on every write hid that a second confirmation was refused and left the first one's tools in force.
"""

import hashlib
import logging
from unittest.mock import patch

import pytest

from app.agents import agent_tool_confirmation
from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService

log = logging.getLogger("test-agent-tool-confirmation-store")


def _service() -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(b"key-A").hexdigest(), log)
    kv.store = InMemoryKeyValueStore(log)
    with patch.dict("os.environ", {"SECRET_KEY": "key-A", "PIPESHUB_HARDENED": "false"}), \
         patch.object(ConfigurationService, "_start_watch", lambda s: None):
        return ConfigurationService(log, kv)


def _jira(*tools: str) -> list[dict[str, object]]:
    return [{"name": "jira", "instanceId": "inst-1", "tools": [{"name": t} for t in tools]}]


async def test_a_second_confirmation_replaces_the_first() -> None:
    config = _service()
    await agent_tool_confirmation.confirm(
        config, "org-1", "agent-1", "admin-1", toolsets=_jira("search_issues"), reason="confirm",
    )
    await agent_tool_confirmation.confirm(
        config, "org-1", "agent-1", "admin-2", toolsets=_jira("search_issues", "list_users"), reason="tool_edit",
    )

    stored = await agent_tool_confirmation.read_confirmation(config, "org-1", "agent-1")
    assert stored is not None
    assert stored["confirmedBy"] == "admin-2"
    assert agent_tool_confirmation.covers(stored, _jira("search_issues", "list_users"))


async def test_a_cleanup_keeps_a_confirmation_an_admin_saves_after_its_read() -> None:
    """A sign-in's cleanup reads a confirmation of the old credential; before it deletes it, an admin confirms the
    agent with the new one. The admin's confirmation survives: the delete applies only to the record it read."""
    config = _service()
    path = agent_tool_confirmation.confirmation_path("org-1", "agent-1")
    stale = {"confirmedBy": "admin-1", "confirmedAt": 1, "credentials": {"inst-1": "v-old"}}
    fresh = {"confirmedBy": "admin-2", "confirmedAt": 2, "credentials": {"inst-1": "v-new"}}
    assert await config.update_config(path, lambda _stored: stale)
    reads = {"get_config": config.get_config, "read_config_for_update": config.read_config_for_update}

    def admin_confirms_after(name: str):  # noqa: ANN202
        async def read(key: str, *args: object, **kwargs: object) -> object:
            answer = await reads[name](key, *args, **kwargs)
            if key == path and not admin_confirms_after.done:  # type: ignore[attr-defined]
                admin_confirms_after.done = True  # type: ignore[attr-defined]
                assert await config.update_config(path, lambda _stored: fresh)
            return answer
        return read

    admin_confirms_after.done = False  # type: ignore[attr-defined]
    with patch.object(config, "get_config", admin_confirms_after("get_config")), \
         patch.object(config, "read_config_for_update", admin_confirms_after("read_config_for_update")):
        from app.api.routes.toolsets import retire_stale_tool_confirmation

        with patch("app.api.routes.toolsets.current_org_id", return_value="org-1"):
            await retire_stale_tool_confirmation(config, "agent-1", "inst-1", "v-new", by_admin=False)

    stored = await agent_tool_confirmation.read_confirmation(config, "org-1", "agent-1")
    assert stored is not None and stored["confirmedBy"] == "admin-2"


async def test_a_cleanup_drops_a_confirmation_of_another_credential() -> None:
    config = _service()
    path = agent_tool_confirmation.confirmation_path("org-1", "agent-1")
    stale = {"confirmedBy": "admin-1", "confirmedAt": 1, "credentials": {"inst-1": "v-old"}}
    assert await config.update_config(path, lambda _stored: stale)

    dropped = await agent_tool_confirmation.forget_unless_it_admits(
        config, "org-1", "agent-1", "inst-1", agent_tool_confirmation.CredentialAccount("v-new", False),
    )

    assert dropped is True
    assert await agent_tool_confirmation.read_confirmation(config, "org-1", "agent-1") is None


async def test_a_confirmation_never_writes_over_one_stored_after_it_read_the_credentials() -> None:
    """While one admin's confirmation reads the agent's credentials, another admin confirms other tools. The first
    confirmation is refused instead of replacing a record it never saw."""
    config = _service()
    path = agent_tool_confirmation.confirmation_path("org-1", "agent-1")
    other = {"confirmedBy": "admin-2", "confirmedAt": 2, "credentials": {"inst-1": "v-new"}}

    async def another_admin_confirms_meanwhile(*_args: object) -> dict[str, str]:
        assert await config.update_config(path, lambda _stored: other)
        return {"inst-1": "v-old"}

    with patch.object(agent_tool_confirmation, "credential_versions", another_admin_confirms_meanwhile), \
         pytest.raises(agent_tool_confirmation.ConfirmationNotSavedError):
        await agent_tool_confirmation.confirm(
            config, "org-1", "agent-1", "admin-1", toolsets=_jira("search_issues"), reason="confirm",
        )

    assert await agent_tool_confirmation.read_confirmation(config, "org-1", "agent-1") == other


async def test_a_confirmation_of_a_credential_replaced_while_it_was_read_is_not_reported_saved() -> None:
    """Nothing is stored yet, and someone who is not an admin replaces the agent's credential after the confirmation
    read its version. The record written does not cover the credential now held, so the gate would hold the agent's
    listing tools: the confirmation is refused rather than answered as confirmed."""
    config = _service()

    async def version_read_before_the_change(*_args: object) -> dict[str, str]:
        return {"inst-1": "v-replaced"}  # the stored credential now carries another version ("" here)

    with patch.object(agent_tool_confirmation, "credential_versions", version_read_before_the_change), \
         pytest.raises(agent_tool_confirmation.ConfirmationNotSavedError):
        await agent_tool_confirmation.confirm(
            config, "org-1", "agent-1", "admin-1", toolsets=_jira("search_issues"), reason="confirm",
        )
