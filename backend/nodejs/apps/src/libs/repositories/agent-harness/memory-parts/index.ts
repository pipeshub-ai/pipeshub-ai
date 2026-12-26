import type {
  PartChangeMarks,
  PartRegistry,
} from '../../../../modules/agent-harness/ports/part-registry';
import type { Tx } from '../../uow';
import { pickHarnessStore } from '../stores';
import { MongoPartRegistry } from './mongo';
import { PgPartRegistry } from './pg';

/**
 * `marks`: what each write tells the memory index, in the write's own unit. Required, so every caller says: a registry
 * that writes parts passes them; `null` only for one that never changes a holder (the org's erasure, whose feed rows go
 * with the org).
 */
export const createPartRegistry = (
  marks: PartChangeMarks<Tx> | null,
): PartRegistry =>
  pickHarnessStore<PartRegistry>('agent-harness/memory-parts', {
    mongo: () => new MongoPartRegistry(marks ?? undefined),
    postgres: () => new PgPartRegistry(marks ?? undefined),
  });
