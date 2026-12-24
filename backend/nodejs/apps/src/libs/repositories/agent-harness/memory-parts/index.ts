import type {
  PartChangeMarks,
  PartRegistry,
} from '../../../../modules/agent-harness/ports/part-registry';
import type { Tx } from '../../uow';
import { pickHarnessStore } from '../stores';
import { MongoPartRegistry } from './mongo';
import { PgPartRegistry } from './pg';

/** `marks`: what each write tells the memory index, in the write's own unit. Every registry that writes parts takes them. */
export const createPartRegistry = (marks?: PartChangeMarks<Tx>): PartRegistry =>
  pickHarnessStore<PartRegistry>('agent-harness/memory-parts', {
    mongo: () => new MongoPartRegistry(marks),
    postgres: () => new PgPartRegistry(marks),
  });
