/**
 * A deleted record's text leaves run histories and memories on a MongoDB replica set (the shared contract), read from
 * the stored documents. Needs MONGO_IT_URI (a replica-set URI); run instructions in execution-store.mongo.itest.ts.
 */
import 'reflect-metadata';
import { ClientSession, Model } from 'mongoose';
import { inMongoTransaction } from '../../../src/libs/repositories/agent-harness/durable-transaction/mongo';
import {
  AgentAdmissionReceiptModel,
  AgentRunModel,
} from '../../../src/libs/repositories/agent-harness/execution/schema/execution.schema';
import { AgentJournalPayloadModel } from '../../../src/libs/repositories/agent-harness/journal/schema/journal.schema';
import { MongoJournalRecordIndex } from '../../../src/libs/repositories/agent-harness/journal-record-index/mongo';
import { AgentJournalRecordRefModel } from '../../../src/libs/repositories/agent-harness/journal-record-index/schema/journal-record-index.schema';
import { MongoMemoryStore } from '../../../src/libs/repositories/agent-harness/memory/mongo';
import { AgentMemoryModel } from '../../../src/libs/repositories/agent-harness/memory/schema/memory.schema';
import { MongoPayloadStore } from '../../../src/libs/repositories/agent-harness/payload-store/mongo';
import { MongoRunHistoryRedactionStore } from '../../../src/libs/repositories/agent-harness/run-history-redaction/mongo';
import { MongoConversationRepository } from '../../../src/libs/repositories/conversation/mongo';
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import Citation from '../../../src/modules/enterprise_search/schema/citation.schema';
import {
  connectHarnessMongo,
  disconnectHarnessMongo,
  registerHarnessModels,
  resetHarnessMongo,
} from './support/harness-mongo';
import { describeRunHistoryRedactionContract } from './support/run-history-redaction-contract';

registerHarnessModels([
  AgentRunModel,
  AgentMemoryModel,
  AgentJournalPayloadModel,
  AgentJournalRecordRefModel,
  ChatSession,
  ChatSessionMessage,
  Citation,
] as unknown as Array<Model<never>>);

describe('run history and memory redaction on a MongoDB replica set', function () {
  this.timeout(60_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);

  describeRunHistoryRedactionContract<ClientSession>('mongo', () => ({
    store: new MongoRunHistoryRedactionStore(),
    payloads: new MongoPayloadStore(),
    index: new MongoJournalRecordIndex(),
    memories: new MongoMemoryStore(),
    conversations: new MongoConversationRepository(),
    transact: (work) => inMongoTransaction(work),
    asOrg: (_orgId, work) => work(),
    seedRun: async (orgId, sessionId, runId, input) => {
      await AgentRunModel.collection.insertOne({ orgId, runId, sessionId, input } as never);
    },
    storedInput: async (orgId, runId) =>
      ((await AgentRunModel.collection.findOne({ orgId, runId }))?.input ?? {}) as Record<string, unknown>,
    seedReceipt: async (orgId, sessionId, runId, scopeKey, input) => {
      await AgentAdmissionReceiptModel.collection.insertOne({
        scopeKey: `${orgId}:${scopeKey}`,
        payloadHash: `hash-${runId}`,
        result: { sessionId, run: { orgId, runId, sessionId, ...(input !== undefined ? { input } : {}) }, created: true },
        createdAt: Date.now(),
      } as never);
    },
    receipt: async (orgId, scopeKey) => {
      const doc = await AgentAdmissionReceiptModel.collection.findOne({ scopeKey: `${orgId}:${scopeKey}` });
      return doc === null ? null : { payloadHash: doc.payloadHash as string, input: (doc.result as any).run.input };
    },
    reset: resetHarnessMongo,
  }));
});
