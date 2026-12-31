import { DATA_EDITION, opensDataEditionOf } from '../../edition';
import { MIGRATION_FLAG_KEY } from '../keyValueStore/migration/kvStoreMigration.service';

/** Install-wide: no org prefix, whatever the edition scopes by org. */
export const DATA_EDITION_KEY = '/system/dataEdition';

// A stamp written by a process starting beside this one is read back on the next attempt.
const STAMP_ATTEMPTS = 3;

// The stamp is read from the store and goes into a log line: bounded and escaped, it cannot forge another line.
const STAMP_SHOWN_CHARS = 64;

export interface EditionStampStore {
  get<T>(key: string): Promise<T | null>;
  getAllKeys(): Promise<string[]>;
  compareAndSet<T>(
    key: string,
    expectedValue: T | null,
    newValue: T,
  ): Promise<boolean>;
}

interface InfoLogger {
  info(message: string, meta?: Record<string, unknown>): void;
}

const shownStamp = (stamp: string): string =>
  JSON.stringify(
    stamp.length > STAMP_SHOWN_CHARS
      ? `${stamp.slice(0, STAMP_SHOWN_CHARS)}…`
      : stamp,
  );

export class DataEditionRefused extends Error {
  constructor(readonly stamped: string) {
    super(
      [
        `PipesHub will not start: its data was written by the ${shownStamp(stamped)} edition, and this build is the "${DATA_EDITION}" edition.`,
        'Each edition keeps its settings in its own layout, so this build would find connectors, AI models and other settings missing.',
        'Start the edition that wrote this data, or give this build its own data (with Docker Compose, a different COMPOSE_PROJECT_NAME gets new volumes).',
      ].join('\n'),
    );
    this.name = 'DataEditionRefused';
  }
}

/** The read-only half, for what would write before enforceDataEdition runs. */
export async function assertOpensDataEdition(
  store: Pick<EditionStampStore, 'get'>,
): Promise<string | null> {
  const stamped = await store.get<string>(DATA_EDITION_KEY);
  if (stamped !== null && !opensDataEditionOf(stamped))
    throw new DataEditionRefused(stamped);
  return stamped;
}

/**
 * Refuses (throws DataEditionRefused) data stamped by an edition this build does not open, and stamps an empty store with
 * this build's edition. Unstamped data that already holds keys predates stamps and may be another edition's, so it is left
 * unstamped (null) and starts as before; each edition stamps only data it knows to be its own. A read or listing that
 * fails rejects: an unreachable store is never taken for an unstamped or an empty one. `onNewStore` runs before the
 * first write to an empty store, and refuses the start by throwing. The copy from etcd marks itself done before this
 * runs, also when there was nothing to copy, so a store with that mark alone is new too.
 */
export async function enforceDataEdition(
  store: EditionStampStore,
  logger: InfoLogger,
  onNewStore: () => void = () => undefined,
): Promise<string | null> {
  for (let attempt = 0; attempt < STAMP_ATTEMPTS; attempt += 1) {
    const stamped = await assertOpensDataEdition(store);
    if (stamped !== null) return stamped;
    const keys = await store.getAllKeys();
    // A stamp written since the read above is checked on the next attempt, not taken for unstamped data.
    if (keys.includes(DATA_EDITION_KEY)) continue;
    if (keys.length > 0) {
      if (keys.every((key) => key === MIGRATION_FLAG_KEY)) onNewStore();
      logger.info('data_edition.unstamped', { edition: DATA_EDITION });
      return null;
    }
    onNewStore();
    if (
      // secret-writes: not a configuration key (the edition stamp, plain text by the key registry, never a secret)
      await store.compareAndSet<string>(DATA_EDITION_KEY, null, DATA_EDITION)
    ) {
      logger.info('data_edition.stamped', { edition: DATA_EDITION });
      return DATA_EDITION;
    }
  }
  throw new Error('data_edition.stamp_unwritten');
}
