/**
 * P7.3 on a MongoDB replica set: the memory store contract (MS-1..MS-6) on
 * `agentMemories` with its migration's indexes, and governed memory through
 * the real admission store, share predicate and conversation (AD, SV-8, ER).
 * Run as execution-store.mongo.itest.ts says.
 */
import 'reflect-metadata';
import { Model } from 'mongoose';
import { expect } from 'chai';
import sinon from 'sinon';
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema';
import { AgentMemoryModel } from '../../../src/libs/repositories/agent-harness/memory/schema/memory.schema';
import { MongoMemoryStore } from '../../../src/libs/repositories/agent-harness/memory/mongo';
import { describeMemoryAdmissionContract } from './support/memory-admission-contract';
import { MEMORY_ORG, describeMemoryStoreContract } from './support/memory-store-contract';
import { mongoCollaboratorBackend } from './support/collaborator-mongo';
import {
  connectHarnessMongo,
  disconnectHarnessMongo,
  registerHarnessModels,
} from './support/harness-mongo';

registerHarnessModels([AgentMemoryModel, ChatSession] as unknown as Array<Model<never>>);

describe('governed memory on a MongoDB replica set (P7.3)', function () {
  this.timeout(60_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);

  const fresh = async (): Promise<MongoMemoryStore> => {
    await AgentMemoryModel.deleteMany({});
    return new MongoMemoryStore();
  };

  describeMemoryStoreContract('mongo replica set', fresh, () => {
    const stub = sinon.stub(AgentMemoryModel, 'updateOne').throws(new Error('retiring failed'));
    return () => stub.restore();
  });

  it('QA-CIT3b2-2: citationsByIds reads through the org_cited_citation index, not the org\'s memories', async () => {
    const store = await fresh();
    await AgentMemoryModel.insertMany(
      Array.from({ length: 2000 }, (_, i) => ({
        _id: `${MEMORY_ORG}:m${i}`, memoryId: `m${i}`, orgId: MEMORY_ORG, scope: 'personal', ownerId: 'u', origin: 'remember',
        kind: 'fact', content: 'x', status: 'accepted', createdAt: i, updatedAt: i,
        ...(i % 10 === 0 ? { citations: [{ citationId: `c${i}`, recordId: `r${i % 50}` }] } : {}),
      })),
    );
    const find = sinon.spy(AgentMemoryModel, 'find');
    try {
      expect((await store.citationsByIds(MEMORY_ORG, ['c10', 'c20', 'c30'])).map((c) => c.citationId).sort()).to.deep.equal(['c10', 'c20', 'c30']);
      const filter = find.firstCall.args[0] as unknown as Record<string, unknown>;
      find.restore();
      const plan = (await AgentMemoryModel.find(filter).explain('executionStats')) as unknown as {
        queryPlanner: { winningPlan: unknown };
        executionStats: { totalDocsExamined: number };
      };
      expect(JSON.stringify(plan.queryPlanner.winningPlan)).to.include('"indexName":"org_cited_citation"');
      expect(plan.executionStats.totalDocsExamined).to.be.at.most(3);
    } finally {
      find.restore();
    }
  });
  describeMemoryAdmissionContract('mongo replica set', mongoCollaboratorBackend, fresh);
});
