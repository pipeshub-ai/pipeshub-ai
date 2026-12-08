"""A stage added to the pipeline from outside the built-in set (``edition_services.extra_pipeline_stages``).

The runtime registers each spec's stage after the built-in ones, builds the stage's IO with its ``io_factory``, runs
at most ``concurrency_limit`` of its jobs at once per consumer, and asks ``enabled_for(org_id)`` before it claims,
skips, publishes or runs a job of the stage for an org. A stage turned off for an org admits no new job and
publishes nothing for it once the turn-off is seen: a job published in the moment between that check and the
turn-off is dropped by the worker unread, and its state is left for the sweep. A job admitted before the turn-off
may still finish and write its state, and a state left from before the turn-off keeps its status: after a turn-on a
finished state is not run again (the stages after it run), and an unfinished one is taken up by the sweep, which
only restamps it, so it never holds newer jobs out of a pass.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.modules.pipeline.models import StageJob, Workload
from app.modules.pipeline.stage import Deadline, Stage, StageIO
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.modules.artifacts.sidecars import ArtifactSidecars
    from app.modules.pipeline.connector_gate import ConnectorDeletingCheck
    from app.modules.pipeline.leases import RecordLeases
    from app.modules.transformers.sink_orchestrator import SinkOrchestrator
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


@dataclass(frozen=True)
class StageResources:
    """What the runtime holds that a stage's IO may need."""

    graph: IGraphDBProvider
    sink: SinkOrchestrator
    config_service: ConfigurationService
    record_leases: RecordLeases
    connector_deleting: ConnectorDeletingCheck
    sidecars: ArtifactSidecars
    logger: logging.Logger


StageIOFactory = Callable[[StageJob, Deadline, StageResources], StageIO]


def _always(_org_id: str) -> bool:
    return True


@dataclass(frozen=True)
class StageSpec:
    """``enabled_for`` is called on the hot path and must answer from memory, without I/O; it raising counts as
    off for that org."""

    stage: Stage[Any]
    io_factory: StageIOFactory
    concurrency_limit: int
    enabled_for: Callable[[str], bool] = _always

    def __post_init__(self) -> None:
        limit = self.concurrency_limit
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(
                f"pipeline stage {getattr(self.stage, 'name', self.stage)!r} needs a concurrency_limit of at least 1"
            )

    @property
    def workload(self) -> Workload:
        return self.stage.workload


def enabled_check(specs: dict[str, StageSpec], logger: logging.Logger) -> Callable[[str, str], bool]:
    """``(stage, org_id) -> bool`` for the coordinator and the worker: built-in stages always run; an added stage
    runs only where its spec says so, and an error in the predicate turns it off rather than on."""

    def enabled(stage: str, org_id: str) -> bool:
        spec = specs.get(stage)
        if spec is None:
            return True
        try:
            return spec.enabled_for(org_id) is True
        except Exception as exc:  # any failure of the predicate means "not on"
            log_event(logger, "pipeline.stage_enabled_failed", level=logging.WARNING, stage=stage,
                      error_class=type(exc).__name__)
            return False

    return enabled


__all__ = ["StageIOFactory", "StageResources", "StageSpec", "enabled_check"]
