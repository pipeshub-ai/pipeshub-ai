import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { randomBytes } from 'node:crypto';
import {
  conversationsExistInternal,
  deleteAgent,
  deleteAgentChatsInternal,
} from '../../../src/modules/enterprise_search/controller/es_controller';
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command';
import { InMemoryMemoryStore } from '../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import { InMemoryAgentErasureQueue } from '../../../src/modules/agent-harness/adapters/in-memory-agent-erasures';
import { Logger } from '../../../src/libs/services/logger.service';
import { ServiceUnavailableError } from '../../../src/libs/errors/http.errors';
import { AGENT_DELETE_CONFIRM_AFTER_MS } from '../../../src/modules/agent-harness/domain/session-erasure';
import { MEMORY_ORG, memoryFixture } from '../agent-harness/support/memory-store-contract';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { useConversationExtensions } from '../../../src/modules/enterprise_search/services/conversation/conversation-extensions';
import { MongoScheduleStore } from '../../../src/libs/repositories/agent-harness/schedules/mongo';
import { loadConfigurationManagerConfig } from '../../../src/modules/configuration_manager/config/config';
import { EncryptionService } from '../../../src/libs/encryptor/encryptor';

/**
 * H2 AM-2..AM-4 (P7.3 open item): deleting an agent erases its agent-scope
 * memories once the query service has deleted it, and only then. H4 AR-2..4
 * and H5 AE-1..AE-5: the erasure's intent is recorded before the delete.
 */

const ORG = MEMORY_ORG;
const appConfig = { aiBackend: 'http://localhost:8000' } as never;

function request(): any {
  return {
    headers: { authorization: 'Bearer t' },
    params: { agentKey: 'agent-x' },
    user: { userId: 'user-1', orgId: ORG },
    context: { requestId: 'req-1' },
  };
}

function response(): any {
  const res: any = { status: sinon.stub(), json: sinon.stub() };
  res.status.returns(res);
  return res;
}

async function seeded(): Promise<InMemoryMemoryStore> {
  const store = new InMemoryMemoryStore();
  await store.propose(memoryFixture({ scope: 'agent', agentKey: 'agent-x' }));
  await store.propose(memoryFixture({ scope: 'agent', agentKey: 'agent-x', status: 'proposed' }));
  await store.propose(memoryFixture({ scope: 'agent', agentKey: 'agent-y' }));
  return store;
}

const agentMemories = async (store: InMemoryMemoryStore, agentKey: string) =>
  (await store.list(ORG, { limit: 50 })).filter((m) => m.agentKey === agentKey);

// The controller logs through the logger it took at module load, which need not be today's `Logger.getInstance()`
// (another file in this mocha worker may have replaced the singleton): spy on the class, which every logger shares.
describe('H2 AM: deleting an agent erases its memories', () => {
  beforeEach(() => setConversationRepository({ softDeleteByAgent: sinon.stub().resolves(0) } as never));
  afterEach(() => {
    sinon.restore();
    setConversationRepository();
  });

  it('AM-2: after the query service deleted it, the agent\'s memories are erased, another agent\'s kept', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { status: 'success' } } as any);
    const info = sinon.spy(Logger.prototype, 'info');
    const store = await seeded();
    const res = response();
    const next = sinon.stub();
    await deleteAgent(appConfig, store)(request(), res, next);
    expect(next.called).to.equal(false);
    expect(res.status.calledWith(200)).to.equal(true);
    expect(await agentMemories(store, 'agent-x')).to.deep.equal([]);
    expect(await agentMemories(store, 'agent-y')).to.have.length(1);
    const logged = info.getCalls().find((call) => call.args[0] === 'memory.agent_erased');
    expect(logged?.args[1]).to.include({ orgId: ORG, agentKey: 'agent-x', erased: 2 });
  });

  for (const statusCode of [403, 404, 500]) {
    it(`AM-3: the query service answers ${statusCode}: nothing is erased`, async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode, data: { detail: 'no' } } as any);
      const store = await seeded();
      const next = sinon.stub();
      await deleteAgent(appConfig, store)(request(), response(), next);
      expect(next.called).to.equal(true);
      expect(await agentMemories(store, 'agent-x')).to.have.length(2);
    });
  }

  it('AM-4: an erasure that fails after the agent was deleted still answers 200, warned once', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any);
    const warn = sinon.spy(Logger.prototype, 'warn');
    const store = await seeded();
    sinon.stub(store, 'eraseAgent').rejects(new Error('mongo down'));
    const res = response();
    const next = sinon.stub();
    await deleteAgent(appConfig, store)(request(), res, next);
    expect(next.called).to.equal(false);
    expect(res.status.calledWith(200)).to.equal(true);
    const warned = warn.getCalls().filter((call) => call.args[0] === 'memory.agent_erase_failed');
    expect(warned).to.have.length(1);
    expect(warned[0]!.args[1]).to.include({ orgId: ORG, agentKey: 'agent-x', errorType: 'Error' });
  });

  it('AR-2 (H4): an erasure that fails after the delete is queued for the retention sweeper', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any);
    const warn = sinon.spy(Logger.prototype, 'warn');
    const store = await seeded();
    sinon.stub(store, 'eraseAgent').rejects(new TypeError('mongo down'));
    const queue = new InMemoryAgentErasureQueue(() => 5);
    const res = response();
    await deleteAgent(appConfig, store, queue)(request(), res, sinon.stub<unknown[]>());
    expect(res.status.calledWith(200)).to.equal(true);
    const [entry] = await queue.due(5, 10);
    expect(entry).to.include({ orgId: ORG, agentKey: 'agent-x', lastErrorType: 'TypeError' });
    const warned = warn.getCalls().filter((call) => call.args[0] === 'memory.agent_erase_failed');
    expect(warned).to.have.length(1);
    expect(warned[0]!.args[1]).to.include({ choice: 'retry_queued' });
  });

  it('AR-3 (H4, H5): the erasure and the enqueue both fail: still 200, the intent left for the sweeper to confirm', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any);
    const warn = sinon.spy(Logger.prototype, 'warn');
    const store = await seeded();
    sinon.stub(store, 'eraseAgent').rejects(new Error('mongo down'));
    const queue = new InMemoryAgentErasureQueue();
    sinon.stub(queue, 'enqueue').rejects(new Error('mongo down'));
    const res = response();
    const next = sinon.stub();
    await deleteAgent(appConfig, store, queue)(request(), res, next);
    expect(next.called).to.equal(false);
    expect(res.status.calledWith(200)).to.equal(true);
    const warned = warn.getCalls().filter((call) => call.args[0] === 'memory.agent_erase_failed');
    expect(warned).to.have.length(1);
    expect(warned[0]!.args[1]).to.include({ choice: 'confirm_by_lookup' });
    const [intent] = await queue.due(Number.MAX_SAFE_INTEGER, 10);
    expect(intent).to.include({ orgId: ORG, agentKey: 'agent-x', confirmed: false });
  });

  it('AR-3 (H4): without a queue composed, a failed erasure is left for an admin', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any);
    const warn = sinon.spy(Logger.prototype, 'warn');
    const store = await seeded();
    sinon.stub(store, 'eraseAgent').rejects(new Error('mongo down'));
    await deleteAgent(appConfig, store)(request(), response(), sinon.stub<unknown[]>());
    const warned = warn.getCalls().filter((call) => call.args[0] === 'memory.agent_erase_failed');
    expect(warned[0]!.args[1]).to.include({ choice: 'left_for_admin' });
  });

  it('AE-1 (H5): the intent is recorded before the query service is asked to delete', async () => {
    const queue = new InMemoryAgentErasureQueue(() => 7);
    const seen: unknown[] = [];
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async () => {
      seen.push(...(await queue.due(Number.MAX_SAFE_INTEGER, 10)));
      return { statusCode: 200, data: {} } as any;
    });
    await deleteAgent(appConfig, await seeded(), queue)(request(), response(), sinon.stub<unknown[]>());
    expect(seen).to.deep.equal([
      {
        orgId: ORG,
        agentKey: 'agent-x',
        confirmed: false,
        failures: 0,
        requestedAt: 7,
        nextAttemptAt: 7 + AGENT_DELETE_CONFIRM_AFTER_MS,
        lastErrorType: null,
      },
    ]);
  });

  it('AE-2 (H5): an intent that cannot be recorded refuses the delete (503); the query service is never asked', async () => {
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any);
    const warn = sinon.spy(Logger.prototype, 'warn');
    const store = await seeded();
    const queue = new InMemoryAgentErasureQueue();
    sinon.stub(queue, 'intend').rejects(new TypeError('mongo down'));
    const res = response();
    const next = sinon.stub();
    await deleteAgent(appConfig, store, queue)(request(), res, next);
    expect(execute.called).to.equal(false);
    expect(res.status.called).to.equal(false);
    const [error] = next.firstCall.args as [ServiceUnavailableError];
    expect(error).to.be.instanceOf(ServiceUnavailableError);
    expect(error.statusCode).to.equal(503);
    expect(error.metadata).to.include({ reasonCode: 'agent_erasure_unrecorded' });
    expect(await agentMemories(store, 'agent-x')).to.have.length(2);
    const warned = warn.getCalls().filter((call) => call.args[0] === 'memory.agent_erase_unrecorded');
    expect(warned).to.have.length(1);
    expect(warned[0]!.args[1]).to.include({ orgId: ORG, agentKey: 'agent-x', errorType: 'TypeError' });
  });

  it('AR-4 (H4), AE-3 (H5): an erasure that succeeds settles the intent', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any);
    const queue = new InMemoryAgentErasureQueue();
    const store = await seeded();
    await deleteAgent(appConfig, store, queue)(request(), response(), sinon.stub<unknown[]>());
    expect(await agentMemories(store, 'agent-x')).to.deep.equal([]);
    expect(await queue.due(Number.MAX_SAFE_INTEGER, 10)).to.deep.equal([]);
  });

  for (const statusCode of [403, 404, 500]) {
    it(`AR-4 (H4), AE-5 (H5): a ${statusCode} refusal erases nothing and leaves only the unconfirmed intent`, async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode, data: {} } as any);
      const queue = new InMemoryAgentErasureQueue();
      const store = await seeded();
      await deleteAgent(appConfig, store, queue)(request(), response(), sinon.stub<unknown[]>());
      expect(await agentMemories(store, 'agent-x')).to.have.length(2);
      const due = await queue.due(Number.MAX_SAFE_INTEGER, 10);
      expect(due.map((entry) => [entry.agentKey, entry.confirmed])).to.deep.equal([['agent-x', false]]);
    });
  }
});

describe('deleting an agent deletes its chats', () => {
  afterEach(() => {
    sinon.restore();
    setConversationRepository();
  });

  const withChats = (softDeleteByAgent: sinon.SinonStub) => {
    setConversationRepository({ softDeleteByAgent } as never);
    return softDeleteByAgent;
  };

  it('after the query service deleted the agent, every chat of it in the org is soft-deleted by the caller', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any);
    const softDelete = withChats(sinon.stub().resolves(3));
    const res = response();
    await deleteAgent(appConfig, await seeded())(request(), res, sinon.stub<unknown[]>());
    expect(res.status.calledWith(200)).to.equal(true);
    expect(softDelete.calledOnceWithExactly(ORG, 'agent-x', 'user-1', undefined, [])).to.equal(true);
  });

  for (const statusCode of [403, 404, 500]) {
    it(`a ${statusCode} from the query service leaves the chats untouched`, async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode, data: {} } as any);
      const softDelete = withChats(sinon.stub().resolves(0));
      const next = sinon.stub();
      await deleteAgent(appConfig, await seeded())(request(), response(), next);
      expect(next.called).to.equal(true);
      expect(softDelete.called).to.equal(false);
    });
  }

  it('a failed chat delete still answers 200 and still erases the memories', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any);
    const warn = sinon.spy(Logger.prototype, 'warn');
    withChats(sinon.stub().rejects(new Error('mongo down')));
    const store = await seeded();
    const res = response();
    await deleteAgent(appConfig, store)(request(), res, sinon.stub<unknown[]>());
    expect(res.status.calledWith(200)).to.equal(true);
    expect(await agentMemories(store, 'agent-x')).to.deep.equal([]);
    const warned = warn.getCalls().filter((call) => call.args[0] === 'agent.chats_delete_failed');
    expect(warned).to.have.length(1);
  });

  it('the internal route deletes the chats of the agent in the token\'s org, by nobody in particular', async () => {
    const softDelete = withChats(sinon.stub().resolves(4));
    const purge = sinon.stub(MongoScheduleStore.prototype, 'purgeAgent').resolves(2);
    const res = response();
    const next = sinon.stub();
    await deleteAgentChatsInternal()(
      { tokenPayload: { orgId: ORG }, params: { agentKey: 'agent-x' } } as any,
      res,
      next,
    );
    expect(next.called).to.equal(false);
    expect(softDelete.calledOnceWithExactly(ORG, 'agent-x', null, undefined, [])).to.equal(true);
    expect(purge.calledOnceWithExactly(ORG, 'agent-x')).to.equal(true);
    expect(res.json.calledWith({ deleted: 4, schedules: 2, slackBots: 0 })).to.equal(true);
  });

  describe('chats a build keeps', () => {
    afterEach(() => useConversationExtensions(undefined));

    const keeping = (
      ready: () => Promise<readonly string[]>,
      over: { deleting?: sinon.SinonStub; keptChats?: sinon.SinonStub } = {},
    ) => {
      const deleting = over.deleting ?? sinon.stub().resolves(ready);
      const keptChats = over.keptChats ?? sinon.stub().resolves([]);
      useConversationExtensions({ agents: { changed: () => undefined, deleting, keptChats } });
      return { deleting, keptChats };
    };

    it('asks the build before the query service deletes the agent, and keeps what it names once the agent is gone', async () => {
      const execute = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any);
      const ready = sinon.stub().resolves(['c1', 'c2']);
      const { deleting } = keeping(ready);
      const softDelete = withChats(sinon.stub().resolves(1));
      const res = response();
      await deleteAgent(appConfig, await seeded())(request(), res, sinon.stub<unknown[]>());
      expect(res.status.calledWith(200)).to.equal(true);
      expect(deleting.calledOnce).to.equal(true);
      expect(deleting.firstCall.args[1]).to.equal('agent-x');
      expect(deleting.calledBefore(execute)).to.equal(true);
      expect(ready.calledAfter(execute)).to.equal(true);
      expect(softDelete.calledOnceWithExactly(ORG, 'agent-x', 'user-1', undefined, ['c1', 'c2'])).to.equal(true);
    });

    it('a refused delete never keeps anything', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 403, data: {} } as any);
      const ready = sinon.stub().resolves(['c1']);
      keeping(ready);
      const softDelete = withChats(sinon.stub().resolves(0));
      const next = sinon.stub();
      await deleteAgent(appConfig, await seeded())(request(), response(), next);
      expect(next.called).to.equal(true);
      expect(ready.called).to.equal(false);
      expect(softDelete.called).to.equal(false);
    });

    for (const [what, over] of [
      ['getting ready fails', { deleting: sinon.stub().rejects(new Error('directory down')) }],
      ['telling the kept chats fails', {}],
    ] as const) {
      it(`when ${what}, every chat goes with the agent, as before`, async () => {
        sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {} } as any);
        keeping(() => Promise.reject(new Error('store down')), over as never);
        const softDelete = withChats(sinon.stub().resolves(2));
        const res = response();
        await deleteAgent(appConfig, await seeded())(request(), res, sinon.stub<unknown[]>());
        expect(res.status.calledWith(200)).to.equal(true);
        expect(softDelete.calledOnceWithExactly(ORG, 'agent-x', 'user-1', undefined, [])).to.equal(true);
      });
    }

    it('the purge keeps the chats the delete kept', async () => {
      const { keptChats } = keeping(() => Promise.resolve([]), { keptChats: sinon.stub().resolves(['c1']) });
      const softDelete = withChats(sinon.stub().resolves(1));
      sinon.stub(MongoScheduleStore.prototype, 'purgeAgent').resolves(0);
      const next = sinon.stub();
      await deleteAgentChatsInternal()(
        { tokenPayload: { orgId: ORG }, params: { agentKey: 'agent-x' } } as any,
        response(),
        next,
      );
      expect(next.called).to.equal(false);
      expect(keptChats.calledOnceWithExactly(ORG, 'agent-x')).to.equal(true);
      expect(softDelete.calledOnceWithExactly(ORG, 'agent-x', null, undefined, ['c1'])).to.equal(true);
    });

    it('a purge that cannot tell the kept chats deletes nothing and fails, so it runs again', async () => {
      keeping(() => Promise.resolve([]), { keptChats: sinon.stub().rejects(new Error('store down')) });
      const softDelete = withChats(sinon.stub().resolves(1));
      const next = sinon.stub();
      await deleteAgentChatsInternal()(
        { tokenPayload: { orgId: ORG }, params: { agentKey: 'agent-x' } } as any,
        response(),
        next,
      );
      expect(next.calledOnce).to.equal(true);
      expect(softDelete.called).to.equal(false);
    });
  });

  it('the internal route refuses a token without an org', async () => {
    const softDelete = withChats(sinon.stub().resolves(0));
    const next = sinon.stub();
    await deleteAgentChatsInternal()({ tokenPayload: {}, params: { agentKey: 'agent-x' } } as any, response(), next);
    expect(next.calledOnce).to.equal(true);
    expect(softDelete.called).to.equal(false);
  });
});

/** The Slack bot store as the config manager keeps it: one encrypted JSON value, written by compare-and-set. */
function slackKv(configs: Array<Record<string, unknown>>) {
  const { algorithm, secretKey } = loadConfigurationManagerConfig();
  const crypt = () => EncryptionService.getInstance(algorithm, secretKey);
  const seeded = configs.map((c) => ({ name: 'bot', botToken: 't', signingSecret: 's', createdAt: '', updatedAt: '', ...c }));
  let stored: string | null = crypt().encrypt(JSON.stringify({ configs: seeded }));
  const kv = {
    writes: 0,
    get: async () => stored,
    compareAndSet: async (_key: string, expected: string | null, next: string) => {
      if (expected !== stored) return false;
      stored = next;
      kv.writes += 1;
      return true;
    },
    configs: () => (JSON.parse(crypt().decrypt(stored as string)) as { configs: Array<Record<string, unknown>> }).configs,
  };
  return kv;
}

describe("the agent purge's internal route and the Slack bots", () => {
  let secret: string | undefined;
  before(() => {
    secret = process.env.SECRET_KEY;
    process.env.SECRET_KEY ??= randomBytes(32).toString('base64');
  });
  after(() => {
    if (secret === undefined) delete process.env.SECRET_KEY;
    else process.env.SECRET_KEY = secret;
  });
  afterEach(() => {
    sinon.restore();
    setConversationRepository();
  });

  it('the internal route points the Slack bots answering as the agent back at the assistant, and only those', async () => {
    setConversationRepository({ softDeleteByAgent: sinon.stub().resolves(0) } as never);
    sinon.stub(MongoScheduleStore.prototype, 'purgeAgent').resolves(0);
    const kv = slackKv([{ id: 'b1', agentId: 'agent-x' }, { id: 'b2', agentId: 'agent-y' }, { id: 'b3' }]);
    const res = response();
    await deleteAgentChatsInternal(kv as never)(
      { tokenPayload: { orgId: ORG }, params: { agentKey: 'agent-x' } } as any,
      res,
      sinon.stub() as never,
    );
    expect(res.json.calledWith({ deleted: 0, schedules: 0, slackBots: 1 })).to.equal(true);
    expect(kv.configs().map((c: { agentId?: string }) => c.agentId ?? null)).to.deep.equal([null, 'agent-y', null]);
    const writes = kv.writes;
    await deleteAgentChatsInternal(kv as never)(
      { tokenPayload: { orgId: ORG }, params: { agentKey: 'agent-x' } } as any,
      response(),
      sinon.stub() as never,
    );
    expect(kv.writes).to.equal(writes);
  });

  it('unreadable Slack bot settings do not keep the agent from being purged', async () => {
    setConversationRepository({ softDeleteByAgent: sinon.stub().resolves(0) } as never);
    sinon.stub(MongoScheduleStore.prototype, 'purgeAgent').resolves(0);
    const res = response();
    const next = sinon.stub();
    const kv = { get: async () => 'not-encrypted', compareAndSet: sinon.stub() };
    await deleteAgentChatsInternal(kv as never)(
      { tokenPayload: { orgId: ORG }, params: { agentKey: 'agent-x' } } as any,
      res,
      next,
    );
    expect(next.called).to.equal(false);
    expect(res.json.calledWith({ deleted: 0, schedules: 0, slackBots: 0 })).to.equal(true);
    expect(kv.compareAndSet.called).to.equal(false);
  });

  it('the internal route fails, and the agent purge keeps the agent, when its schedules cannot be removed', async () => {
    setConversationRepository({ softDeleteByAgent: sinon.stub().resolves(1) } as never);
    sinon.stub(MongoScheduleStore.prototype, 'purgeAgent').rejects(new Error('mongo down'));
    const res = response();
    const next = sinon.stub();
    await deleteAgentChatsInternal()({ tokenPayload: { orgId: ORG }, params: { agentKey: 'agent-x' } } as any, res, next);
    expect(next.calledOnce).to.equal(true);
    expect(res.json.called).to.equal(false);
  });
});

describe('the conversations-exist internal route', () => {
  afterEach(() => {
    sinon.restore();
    setConversationRepository();
  });

  it("answers the ids the token's org holds, deleted ones included", async () => {
    const states = sinon.stub().resolves([
      { orgId: ORG, sessionId: 'a'.repeat(24), isDeleted: true, messages: 0, citations: 0 },
    ]);
    setConversationRepository({ sessionDeletionStates: states } as never);
    const res = response();
    const next = sinon.stub();
    const ids = ['a'.repeat(24), 'b'.repeat(24)];
    await conversationsExistInternal({ tokenPayload: { orgId: ORG }, body: { ids } } as any, res, next);
    expect(next.called).to.equal(false);
    expect(states.calledOnceWithExactly(ORG, ids)).to.equal(true);
    expect(res.json.calledWith({ existing: ['a'.repeat(24)] })).to.equal(true);
  });

  it('refuses a token without an org', async () => {
    const states = sinon.stub().resolves([]);
    setConversationRepository({ sessionDeletionStates: states } as never);
    const next = sinon.stub();
    await conversationsExistInternal({ tokenPayload: {}, body: { ids: ['a'.repeat(24)] } } as any, response(), next);
    expect(next.calledOnce).to.equal(true);
    expect(states.called).to.equal(false);
  });
});
