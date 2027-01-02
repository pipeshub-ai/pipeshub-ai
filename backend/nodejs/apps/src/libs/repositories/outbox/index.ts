import { MongoOutboxRepository } from './mongo';
import { PgOutboxRepository } from './pg';
import { ConnectionLost, PoolTimeout } from '../../db/errors';
import { isMongoConnectionLost } from '../mongo';
import { pickStore } from '../store-select';
import type { OutboxRepository } from './types';

export type * from './types';

/** Whether an outbox call failed because its database, MongoDB or PostgreSQL, could not be reached. */
export const isOutboxConnectionLost = (error: unknown): boolean =>
  error instanceof ConnectionLost ||
  error instanceof PoolTimeout ||
  isMongoConnectionLost(error);

let repo: OutboxRepository | undefined;

export const getOutboxRepository = (): OutboxRepository =>
  (repo ??= pickStore<OutboxRepository>('outbox', {
    postgres: () => new PgOutboxRepository(),
    mongo: () => new MongoOutboxRepository(),
  }));

/** Tests: install a fake, or call with no argument to restore the default. */
export const setOutboxRepository = (r?: OutboxRepository): void => {
  repo = r;
};
