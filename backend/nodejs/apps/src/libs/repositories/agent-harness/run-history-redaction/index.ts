import type { RunHistoryRedactionStore } from '../../../../modules/agent-harness/ports/run-history-redaction';
import type { Tx } from '../../uow';
import { pickHarnessStore } from '../stores';
import { MongoRunHistoryRedactionStore } from './mongo';
import { PgRunHistoryRedactionStore } from './pg';

export const createRunHistoryRedactionStore =
  (): RunHistoryRedactionStore<Tx> =>
    pickHarnessStore<RunHistoryRedactionStore<Tx>>(
      'agent-harness/run-history-redaction',
      {
        mongo: () => new MongoRunHistoryRedactionStore(),
        postgres: () => new PgRunHistoryRedactionStore(),
      },
    );
