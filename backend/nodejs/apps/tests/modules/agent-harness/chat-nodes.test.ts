/**
 * Memory v2 CHAT-3 / CHAT-4: the chat-node reconciliation over a fake conversation store. One pass writes a node for
 * every chat record (id and dates) and removes every node whose chat is no record any more; an outage removes nothing.
 * The real stores run the same journey in `stores/contract/chat-records.contract.ts` (CHAT-06).
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { getCurrentOrgId } from '../../../src/libs/context/orgContext';
import type { ChatMemoryAllowance } from '../../../src/modules/agent-harness/application/chat-records';
import { ChatNodeReconciler, type ChatNodeStore } from '../../../src/modules/agent-harness/application/memory-parts/chat-node-reconciler';
import { CHAT_NODE_RETRY_DELAYS_MS, PartReconciler } from '../../../src/modules/agent-harness/application/memory-parts/part-reconciler';
import { PartChangeConsumer } from '../../../src/modules/agent-harness/application/memory-parts/part-change-consumer';
import type { IMessageConsumer } from '../../../src/libs/types/messaging.types';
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

  it('every page of sessions and of nodes is read, and no call carries more than 500 nodes', async () => {
    const chats: Record<string, FakeChat> = {};
    for (let i = 0; i < 1250; i += 1) chats[`s${String(i).padStart(5, '0')}`] = { owner: 'u1' };
    const { store } = world(chats);
    const nodes = new InMemoryChatNodes();
    const stale = Array.from({ length: 2300 }, (_, i) => ({ recordId: `chat:z${String(i).padStart(5, '0')}`, createdAt: null, lastActivityAt: null }));
    await nodes.sync(ORG, stale, []);
    const calls: Array<{ put: number; remove: number }> = [];
    const sync = nodes.sync.bind(nodes);
    nodes.sync = (org, put, remove) => { calls.push({ put: put.length, remove: remove.length }); return sync(org, put, remove); };
    expect(await new ChatNodeReconciler({ conversations: store, allowance: allowing(), nodes }).reconcileOrg(ORG)).to.deep.equal({ put: 1250, removed: 2300 });
    expect(nodes.nodes.get(ORG)!.size).to.equal(1250);
    expect(calls.every((c) => c.put + c.remove <= 500 && (c.put === 0 || c.remove === 0))).to.equal(true);
    // Removals first.
    expect(calls.map((c) => (c.remove > 0 ? 'r' : 'p')).join('')).to.equal('rrrrrppp');
  });

  it('a pass told to stop writes nothing more and reports nothing; one stopped before it starts reads nothing', async () => {
    const chats: Record<string, FakeChat> = {};
    for (let i = 0; i < 1250; i += 1) chats[`s${String(i).padStart(5, '0')}`] = { owner: 'u1' };
    const { store } = world(chats);
    const nodes = new InMemoryChatNodes();
    let writes = 0;
    const sync = nodes.sync.bind(nodes);
    nodes.sync = (org, put, remove) => { writes += 1; return sync(org, put, remove); };
    const reconciler = new ChatNodeReconciler({ conversations: store, allowance: allowing(), nodes });
    // Three batches of writes are due; the stop comes after the first.
    expect(await reconciler.reconcileOrg(ORG, () => writes >= 1)).to.equal(null);
    expect(writes).to.equal(1);
    let reads = 0;
    const listed = store.listSessionIdsAfter.bind(store);
    store.listSessionIdsAfter = (...args: Parameters<typeof listed>) => { reads += 1; return listed(...args); };
    expect(await reconciler.reconcileOrg(ORG, () => true)).to.equal(null);
    expect([reads, writes]).to.deep.equal([0, 1]);
  });

  it('a write the graph refuses never holds a removal, and each call stands alone; the pass still fails', async () => {
    const { store } = world({ a: { owner: 'u1' } });
    const nodes = new InMemoryChatNodes();
    await nodes.sync(ORG, [{ recordId: 'chat:gone', createdAt: null, lastActivityAt: null }], []);
    const sync = nodes.sync.bind(nodes);
    nodes.sync = async (org, put, remove) => { if (put.length > 0) throw new Error('refused'); return sync(org, put, remove); };
    let raised = 0;
    await new ChatNodeReconciler({ conversations: store, allowance: allowing(), nodes }).reconcileOrg(ORG).catch(() => { raised += 1; });
    expect(raised).to.equal(1);
    expect(nodes.nodes.get(ORG)!.has('chat:gone')).to.equal(false);
    // And the other way round: a refused removal does not stop the writes.
    const other = new InMemoryChatNodes();
    await other.sync(ORG, [{ recordId: 'chat:gone', createdAt: null, lastActivityAt: null }], []);
    const write = other.sync.bind(other);
    other.sync = async (org, put, remove) => { if (remove.length > 0) throw new Error('refused'); return write(org, put, remove); };
    await new ChatNodeReconciler({ conversations: store, allowance: allowing(), nodes: other }).reconcileOrg(ORG).catch(() => { raised += 1; });
    expect(raised).to.equal(2);
    expect(other.nodes.get(ORG)!.has('chat:a')).to.equal(true);
  });

  it('the tombstone removes a deleted or memory-off chat\'s node at once, and keeps a live one', async () => {
    const chats: Record<string, FakeChat> = { a: { owner: 'u1' }, b: { owner: 'u1' } };
    const { store } = world(chats);
    const nodes = new InMemoryChatNodes();
    const reconciler = new ChatNodeReconciler({ conversations: store, allowance: allowing(), nodes });
    await reconciler.reconcileOrg(ORG);
    chats.a!.deleted = true;
    expect(await reconciler.removeIfGone(ORG, 'a')).to.equal(true);
    expect(await reconciler.removeIfGone(ORG, 'b')).to.equal(false);
    expect([...nodes.nodes.get(ORG)!.keys()]).to.deep.equal(['chat:b']);
  });

  it('the change consumer runs the tombstone on a delete, memory or owner change only, and never fails the change on it', async () => {
    const asked: string[] = [];
    const ingestion = { syncMany: async () => [] } as unknown as PartIngestion;
    const logger = { ...silentHarnessLogger, warn: (event: string) => { asked.push(event); } };
    const consumer = new PartChangeConsumer(ingestion, () => ({}) as IMessageConsumer, logger, 1, undefined, undefined, undefined, {
      removeIfGone: async (_org: string, session: string) => { asked.push(session); if (session === 'boom') throw new Error('graph down'); return true; },
    });
    for (const [kind, session] of [['session.deleted', 'd'], ['session.memory', 'm'], ['session.owner', 'o'], ['session.sharing', 's'], ['messages.added', 'x'], ['session.deleted', 'boom']] as const) {
      await consumer.apply({ orgId: ORG, sessionId: session, kind, messageIds: [] });
    }
    await new Promise((resolve) => setImmediate(resolve));
    expect(asked).to.deep.equal(['d', 'm', 'o', 'boom', 'memory_chat_nodes.tombstone_failed']);
  });

  it('a parts failure does not skip the chat nodes, and a chat-node failure logs its status code', async () => {
    const { store } = world({ a: { owner: 'u1' } });
    const nodes = new InMemoryChatNodes();
    await nodes.sync(ORG, [{ recordId: 'chat:deleted', createdAt: null, lastActivityAt: null }], []);
    const ingestion = { syncSession: async () => ({ put: 0, removed: 0, restated: 0 }) } as unknown as PartIngestion;
    const registry = new InMemoryPartRegistry();
    registry.repairOrphans = async () => { throw new Error('registry down'); };
    const warned: Array<Record<string, unknown>> = [];
    const logger = { ...silentHarnessLogger, warn: (_e: string, meta?: Record<string, unknown>) => { warned.push(meta ?? {}); } };
    const failing = new InMemoryChatNodes();
    failing.idsAfter = async () => { throw Object.assign(new Error('refused'), { statusCode: 422 }); };
    for (const n of [nodes, failing]) {
      await new PartReconciler({
        ingestion, registry, conversations: store, orgs: async () => [ORG], orgDeleted: async () => false,
        lease: { tryAcquire: async () => true, release: async () => undefined }, holderId: 'h', logger,
        chatNodes: new ChatNodeReconciler({ conversations: store, allowance: allowing(), nodes: n }),
      }).tick();
    }
    expect([...nodes.nodes.get(ORG)!.keys()]).to.deep.equal(['chat:a']);
    expect(warned.map((m) => [m['event'], m['statusCode']])).to.deep.include(['memory_chat_nodes.reconcile_failed', 422]);
  });

  const passOver = (store: ChatNodeStore, nodes: InMemoryChatNodes, registry: InMemoryPartRegistry, orgDeleted: () => Promise<boolean>, logger = silentHarnessLogger) =>
    new PartReconciler({
      ingestion: { syncSession: async () => ({ put: 0, removed: 0, restated: 0 }) } as unknown as PartIngestion,
      registry, conversations: store, orgs: async () => [ORG], orgDeleted,
      lease: { tryAcquire: async () => true, release: async () => undefined }, holderId: 'h', logger,
      chatNodes: new ChatNodeReconciler({ conversations: store, allowance: allowing(), nodes }),
    });

  it('a registry that cannot list its orgs fails only the sweep: the listed orgs\' chat nodes are still reconciled', async () => {
    const { store } = world({ a: { owner: 'u1' } });
    const nodes = new InMemoryChatNodes();
    const registry = new InMemoryPartRegistry();
    registry.orgs = async () => { throw new Error('registry down'); };
    const warned: string[] = [];
    const logger = { ...silentHarnessLogger, warn: (e: string) => void warned.push(e) };
    const report = await passOver(store, nodes, registry, async () => false, logger).tick();
    expect(report).to.deep.include({ erasedOrgs: 0 });
    expect([...nodes.nodes.get(ORG)!.keys()]).to.deep.equal(['chat:a']);
    expect(warned).to.include('memory_parts.sweep_failed');
  });

  it('an org deleted while the pass wrote its nodes loses them: its erasure may have run before those writes', async () => {
    const { store } = world({ a: { owner: 'u1' }, b: { owner: 'u1' } });
    const nodes = new InMemoryChatNodes();
    let deleted = false;
    const writes = nodes.sync.bind(nodes);
    nodes.sync = async (org, put, remove) => {
      await writes(org, put, remove);
      if (put.length > 0) deleted = true; // the org is deleted, and erased, just after the put
    };
    await passOver(store, nodes, new InMemoryPartRegistry(), async () => deleted).tick();
    expect([...(nodes.nodes.get(ORG)?.keys() ?? [])]).to.deep.equal([]);
  });

  it('an org deleted while a pass that then failed wrote some of its nodes still loses them; the failure is logged', async () => {
    const { store } = world({ a: { owner: 'u1' }, b: { owner: 'u1' } });
    const nodes = new InMemoryChatNodes();
    let deleted = false;
    const writes = nodes.sync.bind(nodes);
    nodes.sync = async (org, put, remove) => {
      await writes(org, put, remove);
      if (put.length > 0) {
        deleted = true; // the org is deleted, and erased, just after the put
        throw Object.assign(new Error('batch failed'), { statusCode: 503 });
      }
    };
    const warned: Array<Record<string, unknown>> = [];
    const logger = { ...silentHarnessLogger, warn: (_e: string, meta?: Record<string, unknown>) => { warned.push(meta ?? {}); } };
    await passOver(store, nodes, new InMemoryPartRegistry(), async () => deleted, logger).tick();
    expect([...(nodes.nodes.get(ORG)?.keys() ?? [])]).to.deep.equal([]);
    expect(warned.map((m) => [m['event'], m['statusCode']])).to.deep.include(['memory_chat_nodes.reconcile_failed', 503]);
  });

  describe('a pass the graph\'s service did not answer', () => {
    const OTHER = 'o2';
    const HOUR_MS = 60 * 60 * 1000;
    const refused = () => Object.assign(new TypeError('fetch failed'), { cause: Object.assign(new Error('connect'), { code: 'ECONNREFUSED' }) });
    let clock: sinon.SinonFakeTimers;
    beforeEach(() => { clock = sinon.useFakeTimers(); });
    afterEach(() => { clock.restore(); });

    /** A started reconciler of two orgs; `fail` decides each org's chat-node pass. */
    const started = (
      fail: (orgId: string) => Error | undefined | Promise<Error | undefined>, holdsLease: () => boolean = () => true,
      isDeleted: (orgId: string) => boolean = () => false,
    ) => {
      const passes: string[] = [];
      const warned: Array<Record<string, unknown>> = [];
      let fullPasses = 0;
      const reconciler = new PartReconciler({
        ingestion: { syncSession: async () => ({ put: 0, removed: 0, restated: 0 }) } as unknown as PartIngestion,
        registry: new InMemoryPartRegistry(), conversations: world({}).store,
        orgs: async () => { fullPasses += 1; return [ORG, OTHER]; }, orgDeleted: async (orgId: string) => isDeleted(orgId),
        lease: { tryAcquire: async () => holdsLease(), release: async () => undefined }, holderId: 'h',
        logger: { ...silentHarnessLogger, warn: (_e: string, meta?: Record<string, unknown>) => { warned.push(meta ?? {}); } },
        chatNodes: {
          reconcileOrg: async (orgId: string) => {
            passes.push(`${orgId}=${String(getCurrentOrgId())}`);
            const error = await fail(orgId);
            if (error !== undefined) throw error;
            return { put: 0, removed: 0 };
          },
          eraseOrg: async () => 0,
        },
      });
      reconciler.start(HOUR_MS);
      return { reconciler, passes, warned, fullPasses: () => fullPasses };
    };

    it('is tried again within minutes, for the org that failed only and under that org, until it is answered', async () => {
      let down = true;
      const run = started((orgId) => (down && orgId === ORG ? refused() : undefined));
      await clock.tickAsync(0);
      expect(run.passes).to.deep.equal([`${ORG}=${ORG}`, `${OTHER}=${OTHER}`]);
      expect(run.warned.map((m) => [m['event'], m['errorType'], m['networkCode']])).to.deep.equal([['memory_chat_nodes.reconcile_failed', 'TypeError', 'ECONNREFUSED']]);
      down = false;
      await clock.tickAsync(CHAT_NODE_RETRY_DELAYS_MS[0]!);
      expect(run.passes.slice(2)).to.deep.equal([`${ORG}=${ORG}`]);
      await clock.tickAsync(HOUR_MS / 2);
      expect(run.passes).to.have.length(3);
      expect(run.fullPasses()).to.equal(1);
      await run.reconciler.stop();
    });

    it('is tried a bounded number of times, then waits for the next full pass, which allows them again', async () => {
      const run = started((orgId) => (orgId === ORG ? Object.assign(new Error('down'), { statusCode: 503 }) : undefined));
      const ofOrg = () => run.passes.filter((p) => p.startsWith(ORG)).length;
      await clock.tickAsync(HOUR_MS - 1);
      expect(ofOrg()).to.equal(1 + CHAT_NODE_RETRY_DELAYS_MS.length);
      expect(run.fullPasses()).to.equal(1);
      await clock.tickAsync(HOUR_MS);
      expect(ofOrg()).to.equal(2 * (1 + CHAT_NODE_RETRY_DELAYS_MS.length));
      await run.reconciler.stop();
    });

    it('is not tried again early when the failure is a refusal or a bug, which no retry heals', async () => {
      const run = started((orgId) => (orgId === ORG ? Object.assign(new Error('refused'), { statusCode: 422 }) : new TypeError('x is not a function')));
      await clock.tickAsync(HOUR_MS - 1);
      expect(run.passes).to.have.length(2);
      await run.reconciler.stop();
    });

    it('leaves no retry of the last period behind once a full pass starts the waits again', async () => {
      // The first pass is answered only after 45 minutes, so its retries reach past the next full pass.
      let first = true;
      const run = started(async (orgId) => {
        if (orgId !== ORG) return undefined;
        if (first) {
          first = false;
          await new Promise((resolve) => { setTimeout(resolve, 45 * 60_000); });
        }
        return refused();
      });
      const ofOrg = () => run.passes.filter((p) => p.startsWith(ORG)).length;
      await clock.tickAsync(HOUR_MS);
      expect(run.fullPasses()).to.equal(2);
      const before = ofOrg();
      await clock.tickAsync(HOUR_MS - 1);
      expect(ofOrg() - before).to.equal(CHAT_NODE_RETRY_DELAYS_MS.length);
      await run.reconciler.stop();
    });

    it('does not cost the full pass that comes due while a retry runs', async () => {
      let answer: (() => void) | undefined;
      let calls = 0;
      const run = started(async (orgId) => {
        if (orgId !== ORG) return undefined;
        calls += 1;
        if (calls === 2) await new Promise<void>((resolve) => { answer = resolve; });
        return calls <= 2 ? refused() : undefined;
      });
      await clock.tickAsync(HOUR_MS);
      expect(run.fullPasses()).to.equal(1);
      answer!();
      await clock.tickAsync(0);
      expect(run.fullPasses()).to.equal(2);
      expect(run.passes.slice(-2)).to.deep.equal([`${ORG}=${ORG}`, `${OTHER}=${OTHER}`]);
      await run.reconciler.stop();
    });

    it('is not tried again for an org that was deleted and erased meanwhile', async () => {
      const run = started((orgId) => (orgId === ORG ? refused() : undefined), () => true, (orgId) => orgId === ORG);
      await clock.tickAsync(HOUR_MS - 1);
      expect(run.passes).to.deep.equal([`${ORG}=${ORG}`, `${OTHER}=${OTHER}`]);
      await run.reconciler.stop();
    });

    it('is not tried again after a stop, nor by a process that lost the lease', async () => {
      const stopped = started(() => refused());
      await clock.tickAsync(0);
      await stopped.reconciler.stop();
      await clock.tickAsync(HOUR_MS);
      expect(stopped.passes).to.have.length(2);

      let leads = true;
      const follower = started(() => refused(), () => leads);
      await clock.tickAsync(0);
      leads = false;
      await clock.tickAsync(HOUR_MS - 1);
      expect(follower.passes).to.have.length(2);
      await follower.reconciler.stop();
    });
  });

  it('erasing an org\'s nodes takes every page, and only its own', async () => {
    const { store } = world({});
    const nodes = new InMemoryChatNodes();
    const many = Array.from({ length: 1203 }, (_, i) => ({ recordId: `chat:${String(i).padStart(5, '0')}`, createdAt: null, lastActivityAt: null }));
    await nodes.sync(ORG, many, []);
    await nodes.sync('o2', [{ recordId: 'chat:other', createdAt: null, lastActivityAt: null }], []);
    const removed = await new ChatNodeReconciler({ conversations: store, allowance: allowing(), nodes }).eraseOrg(ORG);
    expect(removed).to.equal(1203);
    expect([...(nodes.nodes.get(ORG)?.keys() ?? [])]).to.deep.equal([]);
    expect([...nodes.nodes.get('o2')!.keys()]).to.deep.equal(['chat:other']);
  });
});
