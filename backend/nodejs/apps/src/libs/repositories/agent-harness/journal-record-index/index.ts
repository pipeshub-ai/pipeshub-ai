import type { JournalRecordIndex } from '../../../../modules/agent-harness/ports/journal-record-index';
import type { Tx } from '../../uow';
import { pickHarnessStore } from '../stores';
import { MongoJournalRecordIndex } from './mongo';
import { PgJournalRecordIndex } from './pg';

export const createJournalRecordIndex = (): JournalRecordIndex<Tx> =>
  pickHarnessStore<JournalRecordIndex<Tx>>(
    'agent-harness/journal-record-index',
    {
      mongo: () => new MongoJournalRecordIndex(),
      postgres: () => new PgJournalRecordIndex(),
    },
  );
