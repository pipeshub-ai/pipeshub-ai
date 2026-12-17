/**
 * Memory v2 CHAT-3 / CHAT-4: the chat-node reconciliation over a fake conversation store. One pass writes a node for
 * every chat record (id and dates) and removes every node whose chat is no record any more; an outage removes nothing.
 * The real stores run the same journey in `stores/contract/chat-records.contract.ts` (CHAT-06).
 */
import { expect } from 'chai';
import type { ChatMemoryAllowance } from '../../../src/modules/agent-harness/application/chat-records';
import { ChatNodeReconciler, type ChatNodeStore } from '../../../src/modules/agent-harness/application/memory-parts/chat-node-reconciler';
import { PartReconciler } from '../../../src/modules/agent-harness/application/memory-parts/part-reconciler';
import { InMemoryChatNodes } from '../../../src/modules/agent-harness/adapters/in-memory-chat-nodes';
import { InMemoryPartRegistry } from '../../../src/modules/agent-harness/adapters/in-memory-part-registry';
import { silentHarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import type { PartIngestion } from '../../../src/modules/agent-harness/application/memory-parts/part-ingestion';
import type { HarnessSessionRow } from '../../../src/libs/repositories/conversation/types';

const ORG = 'o1';
const audience = { owner: 'u1', shareUsers: [], shareTeams: [] };

interface FakeChat { owner: string; memoryOn?: boolean; temporary?: boolean; classic?: boolean; deleted?: boolean }

function world(chats: Record<string, FakeChat>) {
  const reads = { sessions: 0, messages: 0 };
  const store = {
    listSessionIdsAfter: async (_org: string, after: string | null, limit: number) =>
      Object.keys(chats).sort().filter((id) => after === null || id > after).slice(0, limit),
    findHarnessSession: async (id: string) => {
      reads.sessions += 1;
      const c = chats[id];
      if (c === undefined) return null;
      return { session: { _id: id, orgId: ORG, userId: c.owner, initiator: c.owner, rev: 1, lastActivityAt: 20, createdAt: new Date(10) },
        sessionType: 'chat', nextSeq: 0, ...(c.classic ? {} : { harnessVersion: 'durable-v1' }) } as HarnessSessionRow;
    },
    currentSessionStates: async (_org: string, ids: readonly string[]) =>
      ids.flatMap((sessionId) => {
        const c = chats[sessionId];
        return c === undefined ? [] : [{ sessionId, live: c.deleted !== true, temporary: c.temporary === true, memoryOn: c.memoryOn !== false,
          ownerId: c.owner, agentKey: null, projectId: null, audience, projectVisibility: null, rev: 1, sessionType: 'chat' }];
      }),
    listMessages: async () => { reads.messages += 1; return []; },
    currentPartVersions: async () => [],
  };
  return { store: store as unknown as ChatNodeStore, reads };
}

const allowing = (off: Set<string> = new Set(), asked: string[] = []): ChatMemoryAllowance => ({
  allows: async (_org, owner) => { asked.push(owner); return !off.has(owner); },
});

describe('memory chat nodes (CHAT-3, CHAT-4)', () => {
  it('one pass: a node with its id and dates for each chat record, none for a classic, temporary, memory-off or deleted chat, or an owner whose switch is off', async () => {
    const { store, reads } = world({
      a: { owner: 'u1' }, b: { owner: 'u1', classic: true }, c: { owner: 'u1', temporary: true },
      d: { owner: 'u1', memoryOn: false }, e: { owner: 'u1', deleted: true }, f: { owner: 'u2' }, g: { owner: 'u3' },
    });
    const nodes = new InMemoryChatNodes();
    const asked: string[] = [];
    const report = await new ChatNodeReconciler({ conversations: store, allowance: allowing(new Set(['u3']), asked), nodes }).reconcileOrg(ORG);
    expect([...nodes.nodes.get(ORG)!.values()]).to.deep.equal([
      { recordId: 'chat:a', createdAt: 10, lastActivityAt: 20 },
      { recordId: 'chat:f', createdAt: 10, lastActivityAt: 20 },
    ]);
    expect(report).to.deep.equal({ put: 2, removed: 0 });
    expect(reads.messages).to.equal(0);
    // One read of each owner's switch per pass, however many chats they own.
    expect(asked.sort()).to.deep.equal(['u1', 'u2', 'u3']);
  });

  it('switching memory off, the owner switching theirs off, and deleting the chat remove its node at the next pass', async () => {
    const chats: Record<string, FakeChat> = { a: { owner: 'u1' }, b: { owner: 'u2' }, c: { owner: 'u3' } };
    const { store } = world(chats);
    const nodes = new InMemoryChatNodes();
    const off = new Set<string>();
    const pass = () => new ChatNodeReconciler({ conversations: store, allowance: allowing(off), nodes }).reconcileOrg(ORG);
    await pass();
    chats.a!.memoryOn = false;
    off.add('u2');
    delete chats.c;
    expect(await pass()).to.deep.equal({ put: 0, removed: 3 });
    expect(nodes.nodes.get(ORG)!.size).to.equal(0);
  });

  it('an outage removes nothing: a store, switch or graph that cannot be read fails the pass', async () => {
    const { store } = world({ a: { owner: 'u1' } });
    const nodes = new InMemoryChatNodes();
    await nodes.sync(ORG, [{ recordId: 'chat:gone', createdAt: null, lastActivityAt: null }], []);
    const failing: ChatMemoryAllowance = { allows: async () => { throw new Error('config down'); } };
    let raised = 0;
    await new ChatNodeReconciler({ conversations: store, allowance: failing, nodes }).reconcileOrg(ORG).catch(() => { raised += 1; });
    const broken = new InMemoryChatNodes();
    broken.idsAfter = async () => { throw new Error('graph down'); };
    await new ChatNodeReconciler({ conversations: store, allowance: allowing(), nodes: broken }).reconcileOrg(ORG).catch(() => { raised += 1; });
    expect(raised).to.equal(2);
    expect(nodes.nodes.get(ORG)!.has('chat:gone')).to.equal(true);
  });

  it('the part reconciler runs it for each org, and a chat-node failure leaves the parts report as it is', async () => {
    const { store } = world({ a: { owner: 'u1' } });
    const nodes = new InMemoryChatNodes();
    const ingestion = { syncSession: async () => ({ put: 0, removed: 0, restated: 0 }) } as unknown as PartIngestion;
    const reconciler = (n: InMemoryChatNodes) => new PartReconciler({
      ingestion, registry: new InMemoryPartRegistry(), conversations: store, orgs: async () => [ORG], orgDeleted: async () => false,
      lease: { tryAcquire: async () => true, release: async () => undefined }, holderId: 'h', logger: silentHarnessLogger,
      chatNodes: new ChatNodeReconciler({ conversations: store, allowance: allowing(), nodes: n }),
    });
    expect(await reconciler(nodes).tick()).to.deep.include({ sessions: 1, skipped: 0 });
    expect(nodes.nodes.get(ORG)!.has('chat:a')).to.equal(true);
    const broken = new InMemoryChatNodes();
    broken.sync = async () => { throw new Error('graph down'); };
    expect(await reconciler(broken).tick()).to.deep.include({ sessions: 1, skipped: 0 });
  });
});
