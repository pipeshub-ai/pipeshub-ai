"""A configuration service fake for the eval and replay rigs (DUR2-C1..C4).

The rigs used a ``MagicMock`` (or an ``AsyncMock`` answering ``{}``): a read the
mock could not answer raised ``object MagicMock can't be used in 'await'
expression`` inside the product's guarded readers, which logged it and fell back
to the flag's default, so a rig run looked like a run on a deployment whose
settings are unreadable. This fake answers like ``ConfigurationService.get_config``
from declared nodes: the platform settings carry every platform flag the product
defines, set explicitly; a key nobody declared returns the caller's default and
is recorded in ``misses``, so a test can assert a run read nothing undeclared.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from app.config.constants.service import config_node_constants
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from tests.support.edition_defaults import (
    rig_config_nodes_extra,
    rig_unscoped_key,
    rig_update_config,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

# Every platform flag the product defines, at the value a rig runs with. A flag added to
# ``CONFIG`` fails ``test_rig_config`` until it is declared here.
RIG_PLATFORM_FLAGS: dict[str, bool] = {
    CONFIG.ENABLE_WORKFLOW_BUILDER: False,
    CONFIG.ENABLE_BETA_CONNECTORS: False,
    CONFIG.ENABLE_MCP: False,
    CONFIG.ENABLE_ACTIONS: True,
    CONFIG.ENABLE_VECTOR_STORE_REBUILD: False,
    CONFIG.ENABLE_SKILLS: True,
    CONFIG.ENABLE_USER_CONTEXT: True,
    CONFIG.ENABLE_KNOWLEDGE_PUBLICATIONS: False,
    # The rigs run as an org with the agent harness on (ADR-OPS-08), as they run with its switch on.
    CONFIG.ENABLE_AGENT_HARNESS: True,
    CONFIG.ENABLE_SOFT_DELETE: False,
    CONFIG.ENABLE_NAMED_ENTITY_EXTRACTION: False,
    CONFIG.ENABLE_KH_SCOPE_LISTING: False,
    CONFIG.ENABLE_KH_EXACT_TOTALS: False,
    # Main's flags, at their release defaults (`PLATFORM_FLAG_DEFAULTS`, `UNLISTED_FLAG_DEFAULTS`; the artifact
    # read modes are off unless set).
    CONFIG.ENABLE_API_TOOLSETS: False,
    CONFIG.ENABLE_CLASSIFY_ON_FIRST_USE: False,
    CONFIG.ENABLE_ARTIFACT_WRITE: False,
    CONFIG.ENABLE_ARTIFACT_READ: False,
    CONFIG.ENABLE_ARTIFACT_READ_SHADOW: False,
    CONFIG.ENABLE_KB_PUSH: False,
    CONFIG.ENABLE_CUSTOM_SOURCES: False,
    CONFIG.ENABLE_CODING_SESSIONS: False,
    # Off, as it ships: a rig's tool list has no schedule_create unless a case turns scheduled runs on.
    CONFIG.ENABLE_SCHEDULED_RUNS: False,
    CONFIG.ENABLE_KNOWLEDGE_GRAPH_VIEW: False,
    CONFIG.ENABLE_DASHBOARDS: False,
    CONFIG.ENABLE_SEARCH_RERANK: False,
}


def platform_flag_names() -> set[str]:
    return {value for name, value in vars(CONFIG).items() if name.startswith("ENABLE_") and isinstance(value, str)}


class FakeConfigurationService:
    """``get_config``/``set_config`` over declared nodes; ``prefixes`` answer every key under them."""

    def __init__(
        self,
        nodes: Mapping[str, Any] | None = None,
        *,
        flags: Mapping[str, bool] | None = None,
        prefixes: Mapping[str, Callable[[str], Any]] | None = None,
    ) -> None:
        self._nodes: dict[str, Any] = {
            PLATFORM_SETTINGS_KEY: {"featureFlags": {**RIG_PLATFORM_FLAGS, **(flags or {})}},
            # The rigs keep blobs in fakes, never on local disk. Unset reads as local, and main's knowledge
            # search (#3568 pattern match) would then grep this host's storage directory.
            config_node_constants.STORAGE.value: {"storageType": "s3"},
            # The fixture collection the rigs' agents search (`harness_replay.knowledge_base`): a collection has no
            # connector config, which is what the store holds for it.
            "/services/connectors/kb-eval/config": None,
            # No gateway identity policy saved (main #4428): a durable run binds its actor and reads it.
            config_node_constants.AI_GATEWAY_IDENTITY_POLICY.value: None,
            # No service endpoints saved: a durable run's write disclosure (OWD-18) names its session without a link.
            config_node_constants.ENDPOINTS.value: {},
            # No AI mode chosen: the AI-mode resolver reads the AI models document and finds none, a cloud install.
            config_node_constants.AI_MODELS.value: None,
            # A licence is in force, as the Node backend publishes it.
            "/services/licence/permissionSync": {"allowed": True},
            **rig_config_nodes_extra(),
            **(nodes or {}),
        }
        self._prefixes = dict(prefixes or {})
        self.misses: list[str] = []
        self.reads: list[str] = []
        self._listeners: list[Callable[[str], None]] = []

    def add_change_listener(self, listener: Callable[[str], None]) -> None:
        self._listeners.append(listener)

    def change_feed_seen_at(self) -> float | None:
        """Never delivering: readers of the AI mode keep their shortest cache age."""
        return None

    async def publish_change_heartbeat(self) -> None:
        return None

    def notify(self, key: str) -> None:
        """The store's change notification for ``key``, as a write or delete by another process publishes it."""
        for listener in self._listeners:
            listener(key)

    def put(self, key: str, value: Any) -> None:  # noqa: ANN401
        self._nodes[key] = copy.deepcopy(value)

    def answer(self, prefix: str, answer: Callable[[str], Any]) -> None:
        """Every key under ``prefix`` is answered by ``answer(key)``; the latest declaration wins."""
        others = {key: value for key, value in self._prefixes.items() if key != prefix}
        self._prefixes = {prefix: answer, **others}

    async def get_config(
        self,
        key: str,
        default: Any = None,  # noqa: ANN401
        use_cache: bool = False,
        *,
        raise_on_error: bool = False,
        keep_in_cache: bool = True,
        max_age_seconds: float | None = None,
    ) -> Any:  # noqa: ANN401
        self.reads.append(key)
        if key in self._nodes:
            return copy.deepcopy(self._nodes[key])
        unscoped = rig_unscoped_key(key)
        if unscoped is not None and unscoped in self._nodes:
            return copy.deepcopy(self._nodes[unscoped])
        for prefix, answer in self._prefixes.items():
            if key.startswith(prefix):
                return answer(key)
        self.misses.append(key)
        return default

    async def set_config(
        self, key: str, value: Any, *, ttl_seconds: int | None = None, keep_in_cache: bool = True,  # noqa: ANN401
        raise_on_error: bool = False,
    ) -> bool:
        self._nodes[key] = copy.deepcopy(value)
        return True

    async def update_config(self, key: str, value: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        return await rig_update_config(self, key, value, **kwargs)

    async def create_config_if_absent(
        self, key: str, value: Any, *, ttl_seconds: int | None = None, keep_in_cache: bool = True,  # noqa: ANN401
    ) -> bool:
        if key in self._nodes:
            return False
        return await self.set_config(key, value, ttl_seconds=ttl_seconds, keep_in_cache=keep_in_cache)

    async def compare_and_set_config(self, key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
        """``ConfigurationService.compare_and_set_config``: None expects the key absent."""
        if self._nodes.get(key) != expected:
            return False
        return await self.set_config(key, new)

    async def delete_config(self, key: str) -> bool:
        return self._nodes.pop(key, None) is not None

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [key for key in self._nodes if key.startswith(directory)]


__all__ = ["RIG_PLATFORM_FLAGS", "FakeConfigurationService", "platform_flag_names"]
