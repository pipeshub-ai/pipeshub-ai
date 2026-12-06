"""The janitor: bounded, resumable background clean-up tasks in the connectors service.

Public API (the contract later tasks build on; keep it stable)
--------------------------------------------------------------

Tasks (``task.py``)::

    class JanitorTask(Protocol):
        name: str                      # camelCase, ^[a-z][A-Za-z0-9]{1,63}$, unique across Python and Node
        interval_seconds: float        # default schedule; JANITOR_<NAME>_INTERVAL_SECONDS overrides it
        leased: bool                   # False: runs on every host (per-host temp dirs)
        default_enabled: bool
        default_dry_run: bool          # destructive tasks ship True unless their design says otherwise
        setting_keys: tuple[str, ...]  # dataRetention keys it reads
        async def run_batch(self, ctx: JanitorContext) -> BatchResult: ...

    BatchResult(processed=0, deleted=0, skipped=0, failed=0, more=False, cursor=None, backlog=None)
    JanitorContext(app_container, graph_provider, config_service, raw_config_service, settings, task,
                   cursor, attempts, now_ms, logger); ctx.dry_run

Settings (``settings.py``), ``dataRetention`` in the platform settings::

    DATA_RETENTION_DEFAULTS, BOUNDS
    RetentionSettings.from_config(raw, env=os.environ)
        .age_ms(key)            # ms; KeyError for an undeclared key
        .count("fileVersionsKeep")
        .task(name, default_enabled=..., default_dry_run=...) -> TaskSettings(enabled, dry_run)
    register_age_key(key, default=, low=, high=)   # an age key beyond the shared ones, read from ``extra``
    await load_retention_settings(config_service)  # raises when the settings cannot be read

State (``state.py``): ``STATE_PREFIX = "/services/janitor/"``, ``state_key(name)``, ``TaskState``,
``load_state``/``save_state`` and ``AttemptLedger`` (``blocked(item)``, ``fail(item)``, ``ok(item)``;
5 attempts, reset 7 days after the first failure, at most 1000 items).

Lease (``lease.py``): ``janitor_lock(logger, redis_config, task, owner)`` on ``janitor:<task>:leader``
(``LEASE_TTL_SECONDS = 600``); ``NullLock`` for unleased tasks.

Runner (``runner.py``): ``JanitorRunner(...).tick(task) -> Outcome`` and ``run_forever()``; ``Outcome``.

Registry (``registry.py``): ``default_tasks(app_container, graph_provider)`` is the shared list (add new
shared tasks there); ``build_tasks`` appends ``edition_services.janitor_extra_tasks`` and rejects duplicate
names; ``run_janitor_loop`` / ``start_janitor`` are what ``connectors_main`` starts.

Rules every task follows
------------------------

- One batch is one bounded unit (at most 1000 graph items or 5000 rows). The runner saves the cursor the
  batch returns before the next one starts, so a crash resumes from it.
- Stores in order: blob, vector, key-value and document store first, the graph last (the graph row is how a
  retry finds the rest).
- Every store call goes through its provider (``IGraphDBProvider``, the vector service, ``ConfigurationService``),
  on every backend.
- A second run with nothing left reports ``deleted=0`` and changes nothing.
- In dry-run (``ctx.dry_run``) a task writes nothing; it counts what it would delete in ``deleted``. The runner
  logs ``janitor <task> dry-run: would delete N (...)`` per batch.
- Work for one org runs inside ``for_org(org_id, job=f"janitor.{name}")``; the runner binds
  ``system(f"janitor.{name}")`` around each batch.
- An item that keeps failing goes through ``ctx.attempts``: once ``blocked`` it is skipped and counted in
  ``skipped``, so it does not hold the cursor.

Each tick: interval check, lease, settings (unreadable means nothing runs), the task's ``enabled`` switch,
then batches until the task reports no more, 50 batches or 300 s (``paused``; the next tick continues) or the
lease is lost. A failed batch backs off ``min(interval, 60 s * 2**failures)``.
"""

from app.services.janitor.settings import (
    BOUNDS,
    DATA_RETENTION_DEFAULTS,
    RetentionSettings,
    TaskSettings,
    load_retention_settings,
    register_age_key,
)
from app.services.janitor.state import (
    STATE_PREFIX,
    AttemptLedger,
    TaskState,
    load_state,
    save_state,
    state_key,
)
from app.services.janitor.task import BatchResult, JanitorContext, JanitorTask

__all__ = [
    "BOUNDS",
    "DATA_RETENTION_DEFAULTS",
    "STATE_PREFIX",
    "AttemptLedger",
    "BatchResult",
    "JanitorContext",
    "JanitorTask",
    "RetentionSettings",
    "TaskSettings",
    "TaskState",
    "load_retention_settings",
    "load_state",
    "register_age_key",
    "save_state",
    "state_key",
]
