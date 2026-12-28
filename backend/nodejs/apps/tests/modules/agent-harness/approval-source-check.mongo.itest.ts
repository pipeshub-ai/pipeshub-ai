/**
 * An approval grants no access its person has since lost, on a MongoDB replica set (the shared suite), the record index
 * written by the journal's own appends. Needs MONGO_IT_URI (a replica-set URI); run instructions in
 * execution-store.mongo.itest.ts.
 */
import 'reflect-metadata';
import type { Model } from 'mongoose';
import { HarnessConversationWriter } from '../../../src/libs/repositories/agent-harness/conversation-writer/mongo';
import { MongoDispatchOutbox } from '../../../src/libs/repositories/agent-harness/dispatch-outbox/mongo';
import { inMongoDurableTransaction } from '../../../src/libs/repositories/agent-harness/durable-transaction/mongo';
import { MongoExecutionStore } from '../../../src/libs/repositories/agent-harness/execution/mongo';
import { MongoJournalRecordIndex } from '../../../src/libs/repositories/agent-harness/journal-record-index/mongo';
import { AgentJournalRecordRefModel } from '../../../src/libs/repositories/agent-harness/journal-record-index/schema/journal-record-index.schema';
import type { Tx } from '../../../src/libs/repositories/uow';
import { recordIndexRecorder } from '../../../src/modules/agent-harness/application/journal-record-redaction';
import { RecordingJournalStore } from '../../../src/modules/agent-harness/application/recording-journal-store';
import type { JournalStore } from '../../../src/modules/agent-harness/ports/journal-store';
import { describeApprovalSourceCheckContract } from './support/approval-source-check-contract';
import {
  connectHarnessMongo,
  disconnectHarnessMongo,
  mongoBackend,
  mongoTimeFor,
  registerHarnessModels,
} from './support/harness-mongo';

registerHarnessModels([AgentJournalRecordRefModel] as unknown as Array<
  Model<never>
>);

describe('approvals and lost access on a MongoDB replica set', function () {
  this.timeout(60_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);

  describeApprovalSourceCheckContract<Tx>('mongo', (clock) => {
    const base = mongoBackend({ clock });
    const index = new MongoJournalRecordIndex();
    const journal = new RecordingJournalStore<Tx>(
      base.journal as JournalStore<Tx>,
      [recordIndexRecorder(index)],
    );
    return {
      ...base,
      journal,
      index,
      executionStore: new MongoExecutionStore(
        new HarnessConversationWriter(),
        new MongoDispatchOutbox(),
        mongoTimeFor(clock),
        journal,
      ),
      transact: (work) => inMongoDurableTransaction(work),
    };
  });
});
