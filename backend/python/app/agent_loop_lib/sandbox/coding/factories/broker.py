"""``BrokerCodingSandboxFactory``: ``run_code`` through the sandbox broker process (P5.1).

Takes the Docker backend's options (image, limits, registries) and adds the
broker runtime mode. This process needs no Docker socket; it reaches the
broker over its HTTP API with the worker credential.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import Literal

from app.agent_loop_lib.sandbox.coding.base import (
    CodingSandboxBackend,
    SandboxCapabilities,
    SandboxContext,
)
from app.agent_loop_lib.sandbox.coding.factories.docker import DockerFactoryConfig
from app.agent_loop_lib.sandbox.coding.registry import (
    BackendHealth,
    SandboxBackendFactory,
)

__all__ = ["BrokerCodingSandboxFactory"]

logger = logging.getLogger(__name__)

# Bounds the wait for the client open plus the health GET, so startup and the run_code gate never wait on the client's
# 120 s request timeout; below sandbox_bridge's 3 s wait_for so this answer, with its reason, wins on the gate path.
_HEALTH_TIMEOUT_S = 2.5

# The client open in flight, shared by every probe while it runs, so probes during a slow open do not queue more opens.
_opening: asyncio.Task[object] | None = None


def _open_done(task: asyncio.Task[object]) -> None:
    global _opening
    if _opening is task:
        _opening = None  # a failed open is retried by the next probe; a successful one is cached by the client
    # An open that fails after the probe gave up is logged by the next probe; this only marks it retrieved.
    if not task.cancelled():
        task.exception()


def _shared_open() -> asyncio.Task[object]:
    global _opening
    from app.core.org_context import spawn_detached
    from app.harness.sandbox.client import process_broker_client

    if _opening is None:
        _opening = spawn_detached(process_broker_client.get(), name="sandbox-broker-open")
        _opening.add_done_callback(_open_done)
    return _opening


class BrokerFactoryConfig(DockerFactoryConfig):
    runtime_mode: Literal["docker", "gvisor"] = "docker"


class BrokerCodingSandboxFactory(SandboxBackendFactory):
    backend_name = "broker"
    config_model = BrokerFactoryConfig

    def is_installed(self) -> bool:
        try:
            import aiohttp  # noqa: F401
            return True
        except ImportError:
            return False

    async def health_check(self) -> BackendHealth:
        # One network call to the broker, bounded here; the run_code gate caches the answer (sandbox_bridge).
        from app.utils.error_class import chain_has, log_failure
        from harness_core.sandbox.errors import BrokerUnavailable
        from harness_core.sandbox.failover import FailoverSandboxBroker
        from harness_core.sandbox.types import RuntimeMode

        cfg: BrokerFactoryConfig = self._config  # type: ignore[assignment]
        mode = RuntimeMode(cfg.runtime_mode)
        try:
            async with asyncio.timeout(_HEALTH_TIMEOUT_S):
                # Shielded: a slow first open keeps going after this probe gives up, so a later probe finds the client
                # open instead of cancelling every open (and leaking a half-opened primary).
                client = await asyncio.shield(_shared_open())
                broker = getattr(client, "broker", client)  # the provider wraps the failover broker
                # Failover waits for a provider that offers this mode, not only the first ok one.
                health = await (broker.health(required_mode=mode) if isinstance(broker, FailoverSandboxBroker) else client.health())
        except Exception as exc:
            # A broker that cannot answer is an outage (WARNING, no stack); classify_error would call BrokerUnavailable internal.
            cls = "unavailable" if chain_has(exc, BrokerUnavailable) else None
            log_failure(logger, "coding_sandbox.broker_health_failed", exc, error_class=cls, include_error_text=False)
            return BackendHealth(available=False, reason="sandbox broker unreachable")
        if not health.ok:
            return BackendHealth(available=False, reason="sandbox broker not ready")
        if mode not in health.modes:
            return BackendHealth(available=False, reason=f"sandbox broker does not offer {cfg.runtime_mode}")
        return BackendHealth(available=True)

    def create(self, ctx: SandboxContext) -> CodingSandboxBackend:
        from app.agent_loop_lib.sandbox.coding.broker import BrokerCodingSandbox
        from app.harness.sandbox.client import process_broker_client
        from harness_core.sandbox.types import RuntimeMode

        cfg: BrokerFactoryConfig = self._config  # type: ignore[assignment]
        shared = self._shared
        root = cfg.working_dir_root
        working_dir = os.path.join(root, f"alcs-broker-{uuid.uuid4().hex[:10]}") if root is not None else None
        return BrokerCodingSandbox(
            broker=process_broker_client.get,
            runtime_mode=RuntimeMode(cfg.runtime_mode),
            image=cfg.image,
            working_dir=working_dir,
            memory_limit_mb=cfg.memory_limit_mb,
            cpu_limit=cfg.cpu_limit,
            pids_limit=cfg.pids_limit,
            pip_index_url=cfg.pip_index_url,
            npm_registry=cfg.npm_registry,
            package_allowlist=getattr(shared, "package_allowlist", None),
            package_denylist=getattr(shared, "package_denylist", None) or [],
            image_node_modules=cfg.image_node_modules,
            allow_network=cfg.allow_network,
            context=ctx,
        )

    def capabilities(self) -> SandboxCapabilities:
        from app.agent_loop_lib.sandbox.coding.broker import BrokerCodingSandbox

        cfg: BrokerFactoryConfig = self._config  # type: ignore[assignment]
        return BrokerCodingSandbox.describe_capabilities(allow_network=cfg.allow_network)
