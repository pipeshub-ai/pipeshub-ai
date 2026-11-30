import { DATA_EDITION, opensDataEditionOf } from '../../edition';

/** Install-wide: no org prefix, whatever the edition scopes by org. */
export const DATA_EDITION_KEY = '/system/dataEdition';

// A stamp written by a process starting beside this one is read back on the next attempt.
const STAMP_ATTEMPTS = 3;

export interface EditionStampStore {
  get<T>(key: string): Promise<T | null>;
  compareAndSet<T>(
    key: string,
    expectedValue: T | null,
    newValue: T,
  ): Promise<boolean>;
}

interface InfoLogger {
  info(message: string, meta?: Record<string, unknown>): void;
}

export class DataEditionRefused extends Error {
  constructor(readonly stamped: string) {
    super(
      [
        `PipesHub will not start: its data was written by the "${stamped}" edition, and this build is the "${DATA_EDITION}" edition.`,
        'Each edition keeps its settings in its own layout, so this build would find connectors, AI models and other settings missing.',
        'Start the edition that wrote this data, or give this build its own data (with Docker Compose, a different COMPOSE_PROJECT_NAME gets new volumes).',
      ].join('\n'),
    );
    this.name = 'DataEditionRefused';
  }
}

/**
 * Stamps unstamped data with this build's edition, and refuses (throws DataEditionRefused) data stamped by an edition this
 * build does not open. A read that fails rejects: an unreachable store is never taken for an unstamped one.
 */
export async function enforceDataEdition(
  store: EditionStampStore,
  logger: InfoLogger,
): Promise<string> {
  for (let attempt = 0; attempt < STAMP_ATTEMPTS; attempt += 1) {
    const stamped = await store.get<string>(DATA_EDITION_KEY);
    if (stamped !== null) {
      if (!opensDataEditionOf(stamped)) throw new DataEditionRefused(stamped);
      return stamped;
    }
    if (
      await store.compareAndSet<string>(DATA_EDITION_KEY, null, DATA_EDITION)
    ) {
      logger.info('data_edition.stamped', { edition: DATA_EDITION });
      return DATA_EDITION;
    }
  }
  throw new Error('data_edition.stamp_unwritten');
}
