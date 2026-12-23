"""An agent's tool confirmation through the real configuration service: a later confirmation replaces an earlier one.

The confirmation key is secret-bearing, and the real ``set_config`` only creates such a key. A fake that overwrites
on every write hid that a second confirmation was refused and left the first one's tools in force.
"""

import hashlib
import logging
from unittest.mock import patch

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
