/**
 * A deleted record's text leaves the journal on a MongoDB replica set (the shared contract), read from the stored
 * documents. Needs MONGO_IT_URI (a replica-set URI); run instructions in execution-store.mongo.itest.ts.
 */
import 'reflect-metadata';
import { ClientSession, Model } from 'mongoose';
import { inMongoTransaction } from '../../../src/libs/repositories/agent-harness/durable-transaction/mongo';
import {
  AgentJournalPayloadModel,
  SessionEventModel,
  SessionStreamCounterModel,
} from '../../../src/libs/repositories/agent-harness/journal/schema/journal.schema';
import { MongoJournalStore } from '../../../src/libs/repositories/agent-harness/journal/mongo';
import { MongoJournalRecordIndex } from '../../../src/libs/repositories/agent-harness/journal-record-index/mongo';
import { AgentJournalRecordRefModel } from '../../../src/libs/repositories/agent-harness/journal-record-index/schema/journal-record-index.schema';
import { MongoPayloadStore } from '../../../src/libs/repositories/agent-harness/payload-store/mongo';
import {
  connectHarnessMongo,
  disconnectHarnessMongo,
  registerHarnessModels,
  resetHarnessMongo,
} from './support/harness-mongo';
import { describeJournalRecordRedactionContract } from './support/journal-record-redaction-contract';

registerHarnessModels([
  SessionEventModel,
  SessionStreamCounterModel,
  AgentJournalPayloadModel,
  AgentJournalRecordRefModel,
] as unknown as Array<Model<never>>);

describe('journal record redaction on a MongoDB replica set', function () {
  this.timeout(60_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);

  describeJournalRecordRedactionContract<ClientSession>('mongo', () => ({
    journal: new MongoJournalStore(),
    payloads: new MongoPayloadStore(),
    index: new MongoJournalRecordIndex(),
    transact: (work) => inMongoTransaction(work),
    asOrg: (_orgId, work) => work(),
    beganBeforeIndex: async (orgId, streamId) => {
      await SessionStreamCounterModel.updateOne({ orgId, streamId }, { $unset: { refsIndexed: '' } });
    },
    storedPayloads: async (orgId) =>
      (await AgentJournalPayloadModel.find({ orgId }).lean()).map((doc) => {
        const bytes = doc.bytes as unknown as Buffer | { buffer: Uint8Array };
        return Buffer.isBuffer(bytes) ? bytes : Buffer.from(bytes.buffer);
      }),
    reset: resetHarnessMongo,
  }));
});
