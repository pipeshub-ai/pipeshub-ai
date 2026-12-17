"""What a run's model spend is recorded and checked as beyond its ledger account: an extension point, ``RunUsagePort``.

The run's budget ledger (``MeteredTransport``) bounds the run by its own budget. A build that also records every
model call of the run where the rest of the product's usage is recorded, or checks a balance the person or the org
draws on before the run spends, supplies ``RunUsagePort`` (``edition_services.harness_edition``). The assembler asks it in the attempt's own task, after the
run's model is built and before the run's first model call (``begin``), and ends what it began when the attempt
closes (``RunUsageScope.end``). Each of the attempt's tool calls binds it again in the task that runs the call
(``RunUsageScope.bound``): an engine's tools run on the tool gateway's tasks, not the attempt's. A worker process that runs attempts starts it before it claims any (``start``) and
stops it on shutdown (``stop``). An engine's run reaches its model through the model gateway instead, which starts and
stops it as well and records and checks each call through ``gateway_usage``.

This build's ``NO_RUN_USAGE`` does nothing: a run's spend is its ledger account's alone.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Final

from app import edition_services
from harness_core.gateway.usage import NO_GATEWAY_USAGE, GatewayUsage

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from app.harness.assembly.context import RunContext
    from app.harness.assembly.model import ResolvedModel
    from harness_core.logs import HarnessLog


class RunUsageScope:
    """What ``RunUsagePort.begin`` began for one attempt."""

    def bound(self) -> AbstractContextManager[object]:
        """Binds the task about to run one of the attempt's tool calls, as ``begin`` bound the attempt's own task: an
        engine's tools run on the tool gateway's tasks, which never saw it. Entered and left in that task."""
        return contextlib.nullcontext()

    async def end(self) -> None:
        """The attempt has ended (or failed to build): settle what was begun. Called once; never raises."""


NO_RUN_USAGE_SCOPE: Final = RunUsageScope()


class RunUsagePort:
    """Records and checks a run's model spend beyond its ledger account. This class is the no-op default."""

    async def start(self, config_service: object) -> None:
        """A worker process is about to claim runs. Never raises."""
        del config_service

    async def stop(self) -> None:
        """The worker process is shutting down. Never raises."""

    async def begin(self, run: RunContext, model: ResolvedModel, log: HarnessLog) -> RunUsageScope:
        """Binds the attempt's task for its model calls. May raise ``RunRefused`` when the run must not spend."""
        del run, model, log
        return NO_RUN_USAGE_SCOPE

    def gateway_usage(self) -> GatewayUsage:
        """What the model gateway records and checks each engine call through, once ``start`` has run."""
        return NO_GATEWAY_USAGE


NO_RUN_USAGE: Final = RunUsagePort()


def run_usage() -> RunUsagePort:
    """The ``RunUsagePort`` supplied to the harness; ``NO_RUN_USAGE`` in this build."""
    return edition_services.harness_edition().port(RunUsagePort, NO_RUN_USAGE)


__all__ = ["NO_RUN_USAGE", "NO_RUN_USAGE_SCOPE", "RunUsagePort", "RunUsageScope", "run_usage"]
