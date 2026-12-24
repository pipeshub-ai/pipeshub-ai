import type { PartRegistry } from '../../../../modules/agent-harness/ports/part-registry';
import { pickHarnessStore } from '../stores';
import { MongoPartRegistry } from './mongo';
import { PgPartRegistry } from './pg';

export const createPartRegistry = (): PartRegistry =>
  pickHarnessStore<PartRegistry>('agent-harness/memory-parts', {
    mongo: () => new MongoPartRegistry(),
    postgres: () => new PgPartRegistry(),
  });
