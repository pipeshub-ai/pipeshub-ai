"""What a run's model spend is recorded and checked as beyond its ledger account: an extension point, ``RunUsagePort``.

The run's budget ledger (``MeteredTransport``) bounds the run by its own budget. A build that also records every
model call of the run where the rest of the product's usage is recorded, or checks a balance the person or the org
draws on before the run spends, supplies ``RunUsagePort`` (``edition_services.harness_edition``). The assembler asks it in the attempt's own task, after the
run's model is built and before the run's first model call (``begin``), and ends what it began when the attempt
closes (``RunUsageScope.end``). A worker process that runs attempts starts it before it claims any (``start``) and
stops it on shutdown (``stop``).

This build's ``NO_RUN_USAGE`` does nothing: a run's spend is its ledger account's alone.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from app import edition_services

if TYPE_CHECKING:
    from app.harness.assembly.context import RunContext
    from app.harness.assembly.model import ResolvedModel
    from harness_core.logs import HarnessLog


class RunUsageScope:
    """What ``RunUsagePort.begin`` began for one attempt."""

    async def end(self) -> None:
        """The attempt has ended (or failed to build): settle what was begun. Called once; never raises."""


NO_RUN_USAGE_SCOPE: Final = RunUsageScope()


class RunUsagePort:
    """Records and checks a run's model spend beyond its ledger account. This class is the no-op default.

    Not ``harness_core``'s ``RunUsage``, the token counts ``Agent.usage`` accumulates over one run.
    """

    async def start(self, config_service: object) -> None:
        """A worker process is about to claim runs. Never raises."""
        del config_service

    async def stop(self) -> None:
        """The worker process is shutting down. Never raises."""

    async def begin(self, run: RunContext, model: ResolvedModel, log: HarnessLog) -> RunUsageScope:
        """Binds the attempt's task for its model calls. May raise ``RunRefused`` when the run must not spend."""
        del run, model, log
        return NO_RUN_USAGE_SCOPE


NO_RUN_USAGE: Final = RunUsagePort()


def run_usage() -> RunUsagePort:
    """The ``RunUsagePort`` supplied to the harness; ``NO_RUN_USAGE`` in this build."""
    return edition_services.harness_edition().port(RunUsagePort, NO_RUN_USAGE)


# shortcut: the old name, still imported (and used as the port key) by builds that supply this port; drop once they import RunUsagePort.
RunUsage = RunUsagePort

__all__ = ["NO_RUN_USAGE", "NO_RUN_USAGE_SCOPE", "RunUsagePort", "RunUsageScope", "run_usage"]
