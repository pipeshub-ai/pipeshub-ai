/**
 * The Node janitor: bounded, resumable background clean-up tasks for Node-owned data.
 *
 * Public API (later tasks build on it; keep it stable):
 * - `JanitorTask`, `JanitorBatchResult`, `JanitorContext`, `JanitorDeps`, `JanitorKv` (`types.ts`); the rules every
 *   task follows are on `JanitorTask`.
 * - `ossJanitorTasks(deps)` is the shared list (add shared tasks there); `buildJanitorTasks(deps, editionBoot)` appends
 *   `editionBoot.janitorTasks?.(deps)`, rejects bad or duplicate names and drops unavailable tasks.
 * - `JanitorRunner` (`start`, `stop`, `tick(task) -> Outcome`), `Outcome`, `janitorDisabled()`.
 * - State: `stateKey(name)` = `/services/janitor/<name>/state`, `loadState`/`saveState`, `AttemptLedger`
 *   (5 attempts, reset 7 days after the first failure, at most 1000 items). Same JSON as the Python janitor.
 * - Lease: `kvLeaseFactory(kv)` (compare-and-set on `/services/janitor/<name>/lease`, 600 s), `nullLease`.
 * - Status: `readJanitorStatus(kv)` (`GET /api/v1/configurationManager/platform/janitor`), both services' tasks.
 * - `forEachOrg(ctx, { includeDeleted }, page)`: one batch of a task that walks every organisation in id order.
 * - Settings: `readRetention(kv)` fails closed; windows come from `retentionMs(settings, key)` and switches from
 *   `taskSwitches` in `libs/janitor/data-retention.ts`.
 *
 * Environment: `JANITOR_DISABLED=true`, `JANITOR_STARTUP_GRACE_SECONDS` (120), `JANITOR_TICK_SECONDS` (60),
 * `JANITOR_<TASK>_INTERVAL_SECONDS`, `JANITOR_<TASK>_DRY_RUN`, `DATA_RETENTION_<KEY>_SECONDS`.
 */
export * from './types';
export {
  AttemptLedger,
  STATE_PREFIX,
  loadState,
  saveState,
  stateFromStored,
  stateKey,
} from './state';
export type { TaskState } from './state';
export { LEASE_TTL_MS, kvLeaseFactory, leaseKey, nullLease } from './lease';
export type { JanitorLease, LeaseFactory } from './lease';
export {
  readJanitorRetention,
  readRetention,
  setJanitorRetentionReader,
} from './settings';
export {
  JanitorNotSetUpError,
  JanitorRunner,
  Outcome,
  SETTINGS_RETRY_MS,
  janitorDisabled,
  retentionEnvOverrides,
  taskIntervalMs,
} from './runner';
export {
  buildJanitorTasks,
  ossJanitorTasks,
  registeredJanitorTaskNames,
} from './registry';
export { forEachOrg } from './orgs';
export type { ForEachOrgOptions, OrgPage } from './orgs';
export { readJanitorStatus } from './status';
export type { JanitorTaskStatus } from './status';
