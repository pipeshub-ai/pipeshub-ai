"""What a janitor task is, and what one batch of it reports. See the package docstring for the rules a task follows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.settings import RetentionSettings, TaskSettings
    from app.services.janitor.state import AttemptLedger


@dataclass
class BatchResult:
    processed: int = 0
    deleted: int = 0          # would-delete in dry-run
    skipped: int = 0          # kept by a rule (keep-set, attempts exhausted)
    failed: int = 0
    more: bool = False        # run another batch in this tick
    cursor: dict[str, Any] | None = None   # replaces the stored cursor when not None
    backlog: int | None = None             # optional gauge


@dataclass
class JanitorContext:
    app_container: Any
    graph_provider: IGraphDBProvider | None
    config_service: ConfigurationService   # where dataRetention is read (the settings scope)
    raw_config_service: ConfigurationService
    settings: RetentionSettings
    task: TaskSettings
    cursor: dict[str, Any]
    attempts: AttemptLedger
    now_ms: int
    logger: Logger

    @property
    def dry_run(self) -> bool:
        return self.task.dry_run


@runtime_checkable
class JanitorTask(Protocol):
    name: str                     # camelCase, unique across Python and Node
    interval_seconds: float       # default schedule; JANITOR_<NAME>_INTERVAL_SECONDS overrides it
    leased: bool                  # False: runs on every host (temp dirs)
    default_enabled: bool
    default_dry_run: bool
    setting_keys: tuple[str, ...]  # dataRetention keys it reads

    async def run_batch(self, ctx: JanitorContext) -> BatchResult: ...
