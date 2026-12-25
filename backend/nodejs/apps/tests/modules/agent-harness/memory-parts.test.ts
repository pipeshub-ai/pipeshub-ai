/**
 * MEM-V2 V1.1 PR 3 in one process: the scope-free key, the reference registry, the change consumer and the reconciler
 * over a conversation store kept in memory. The same rules on MongoDB and PostgreSQL are the shared contract
 * `tests/stores/contract/memory-parts.contract.ts`.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import type {
  HarnessSessionRow,
  MessageDto,
  PartVersionDto,
} from '../../../src/libs/repositories/conversation/types';
import {
  PartPoisonError,
  contentHashOf,
  contentKeyOf,
  registrationOf,
} from '../../../src/modules/agent-harness/domain/memory-parts';
import { InMemoryPartRegistry } from '../../../src/modules/agent-harness/adapters/in-memory-part-registry';
import {
  PartIngestion,
  type PartSourceStore,
} from '../../../src/modules/agent-harness/application/memory-parts/part-ingestion';
import {
  changeOf,
  PART_SYNC_ATTEMPTS,
  PartChangeConsumer,
} from '../../../src/modules/agent-harness/application/memory-parts/part-change-consumer';
import { PartReconciler } from '../../../src/modules/agent-harness/application/memory-parts/part-reconciler';
import { erasedAuthorsVia } from '../../../src/modules/agent-harness/binders/memory-parts';
import { describePartRegistryContract } from './support/part-registry-contract';
import { withMemoryParts } from '../../../src/modules/agent-harness/application/memory-parts/part-erasure';
import { silentHarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import type { IMessageConsumer } from '../../../src/libs/types/messaging.types';
import { ServiceUnavailableError } from '../../../src/libs/errors/http.errors';
import { getCurrentOrgId, makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';

const ORG = '0000000000000000000000a1';
const OWNER = '0000000000000000000000b1';

interface FakeSession {
  deleted?: boolean;
  temporary?: boolean;
  durable?: boolean;
  memoryOff?: boolean;
  projectId?: string;
  origin?: unknown;
  messages: Array<{ id: string; type: string; content: string; at: number; rev: number; removed?: boolean; authorUserId?: string }>;
}

/** The four reads the parts layer makes, over plain objects. */
class FakeConversations implements PartSourceStore {
  readonly sessions = new Map<string, FakeSession>();

  findHarnessSession(id: string): Promise<HarnessSessionRow | null> {
    const s = this.sessions.get(id);
    if (s === undefined) return Promise.resolve(null);
    return Promise.resolve({
      session: {
        _id: id,
        orgId: ORG,
        userId: OWNER,
        initiator: OWNER,
        isDeleted: s.deleted === true,
        isTemporary: s.temporary === true,
        ...(s.projectId !== undefined ? { projectId: s.projectId } : {}),
        ...(s.origin !== undefined ? { metadata: { origin: s.origin } } : {}),
      },
      sessionType: 'chat',
      nextSeq: 0,
      ...(s.durable !== false ? { harnessVersion: 'durable-v1' as const } : {}),
      ...(s.memoryOff === true ? { memoryOff: true as const } : {}),
    });
  }

  private dto(sessionId: string, m: FakeSession['messages'][number], seq: number): MessageDto {
    return {
      _id: m.id,
      sessionId,
      orgId: ORG,
      seq,
      messageType: m.type as MessageDto['messageType'],
      content: m.content,
      createdAt: new Date(m.at),
      ...(m.authorUserId !== undefined ? { authorUserId: m.authorUserId } : {}),
    };
  }

  listMessages(sessionId: string, q: { afterSeq?: number; limit?: number; messageTypes?: readonly string[] }) {
    const s = this.sessions.get(sessionId);
    const rows = (s?.messages ?? [])
      .map((m, seq) => ({ m, seq }))
      .filter(({ m, seq }) => !m.removed && seq > (q.afterSeq ?? -1) && (q.messageTypes?.includes(m.type) ?? true))
      .slice(0, q.limit ?? 1000)
      .map(({ m, seq }) => ({ dto: this.dto(sessionId, m, seq) }));
    return Promise.resolve(rows);
  }

  findMessage(sessionId: string, _orgId: string, messageId: string) {
    const s = this.sessions.get(sessionId);
    const seq = s?.messages.findIndex((m) => m.id === messageId) ?? -1;
    const m = seq >= 0 ? s!.messages[seq]! : undefined;
    return Promise.resolve(m === undefined || m.removed ? null : this.dto(sessionId, m, seq));
  }

  currentPartVersions(_orgId: string, ids: readonly string[]): Promise<PartVersionDto[]> {
    const out: PartVersionDto[] = [];
    for (const [sessionId, s] of this.sessions) {
      for (const m of s.messages) {
        if (!ids.includes(m.id) || s.deleted) continue;
        out.push({
          messageId: m.id,
          sessionId,
          contentRev: m.rev,
          content: m.content,
          messageType: m.type,
          createdAt: m.at,
          ...(m.authorUserId !== undefined ? { authorUserId: m.authorUserId } : {}),
          removed: m.removed === true,
          session: {
            live: true,
            temporary: s.temporary === true,
            memoryOn: s.memoryOff !== true,
            ownerId: OWNER,
            agentKey: null,
            projectId: s.projectId ?? null,
            audience: { owner: OWNER, shareUsers: [], shareTeams: [] },
          },
        });
      }
    }
    return Promise.resolve(out);
  }

  listSessionIdsAfter(_orgId: string, after: string | null, limit: number) {
    return Promise.resolve([...this.sessions.keys()].sort().filter((id) => after === null || id > after).slice(0, limit));
  }
}

const turn = (id: string, at: number, q = 'I live in Pune', a = 'Noted'): FakeSession['messages'] => [
  { id: `${id}q`, type: 'user_query', content: q, at, rev: 0 },
  { id: `${id}a`, type: 'bot_response', content: a, at: at + 1, rev: 0 },
  { id: `${id}t`, type: 'tool_call', content: 'a tool row is never a part', at: at + 2, rev: 0 },
];

const ALWAYS = { tryAcquire: () => Promise.resolve(true), release: () => Promise.resolve() };

describePartRegistryContract({
  registry: new InMemoryPartRegistry(),
  newId: () => Math.random().toString(16).slice(2).padEnd(24, '0').slice(0, 24),
});

describe('memory parts (MEM-V2 V1.1 PR 3)', () => {
  let store: FakeConversations;
  let registry: InMemoryPartRegistry;
  let ingestion: PartIngestion;
  beforeEach(() => {
    store = new FakeConversations();
    registry = new InMemoryPartRegistry(() => 7);
    ingestion = new PartIngestion(store, registry);
  });

  describe('contentKey', () => {
    it('is the same for the same author, speaker, time and text, and names no scope or container', () => {
      const k = { authorId: 'u', speaker: 'user' as const, saidAt: 1, text: 'hi' };
      expect(contentKeyOf(k)).to.equal(contentKeyOf({ ...k }));
      for (const other of [{ authorId: 'v' }, { speaker: 'assistant' as const }, { saidAt: 2 }, { text: 'ho' }]) {
        expect(contentKeyOf({ ...k, ...other })).to.not.equal(contentKeyOf(k));
      }
      const state = { contentRev: 0, suspended: false, agentKey: null };
      const message = { messageId: 'm', messageType: 'user_query', content: 'hi', createdAt: 1 };
      const inP1 = registrationOf('s1', 'u', message, { ...state, projectId: 'p1' })!;
      const inP2 = registrationOf('s2', 'u', message, { ...state, projectId: 'p2' })!;
      expect(inP1.part.contentKey).to.equal(inP2.part.contentKey);
      expect(inP1.holder.partVersionId).to.equal(`s1:m:user:0:${inP1.holder.contentHash.slice(0, 16)}`);
    });

    it('a message that is not a part, another member\'s copied turn, or one with no time is not registered', () => {
      const state = { contentRev: 0, suspended: false, projectId: null, agentKey: null };
      expect(registrationOf('s', 'u', { messageId: 'm', messageType: 'tool_call', content: 'x', createdAt: 1 }, state)).to.equal(null);
      expect(registrationOf('s', 'u', { messageId: 'm', messageType: 'user_query', content: 'x', createdAt: 1, foreignTurn: true }, state)).to.equal(null);
      expect(registrationOf('s', 'u', { messageId: 'm', messageType: 'user_query', content: 'x' }, state)).to.equal(null);
      expect(contentHashOf({ content: 'x', parts: [] })).to.equal(contentHashOf({ content: 'x' }));
      // A type named like an inherited property is no part (review of #8109).
      const plain = { contentRev: 0, suspended: false, projectId: null, agentKey: null };
      for (const messageType of ['constructor', 'toString', '__proto__'])
        expect(registrationOf('s', 'u', { messageId: 'm', messageType, content: 'x', createdAt: 1 }, plain), messageType).to.equal(null);
      // U+0000 is not text: the stores compare without it and PostgreSQL cannot keep it (review of #8109).
      expect(contentHashOf({ content: 'edi\u0000ted' })).to.equal(contentHashOf({ content: 'edited' }));
      expect(contentKeyOf({ authorId: 'u', speaker: 'user', saidAt: 1, text: 'a\u0000b' })).to.equal(
        contentKeyOf({ authorId: 'u', speaker: 'user', saidAt: 1, text: 'ab' }),
      );
    });
  });

  describe('text that is not well formed', () => {
    it('a lone surrogate is read as U+FFFD before hashing: the message registers, as both stores read it back', () => {
      const state = { contentRev: 0, suspended: false, projectId: null, agentKey: null };
      const broken = registrationOf('s', 'u', { messageId: 'm', messageType: 'user_query', content: 'cafe \uD83D', createdAt: 1 }, state);
      const stored = registrationOf('s', 'u', { messageId: 'm', messageType: 'user_query', content: 'cafe \uFFFD', createdAt: 1 }, state);
      expect(broken?.part.contentKey).to.equal(stored?.part.contentKey);
      expect(broken?.holder.contentHash).to.equal(stored?.holder.contentHash);
      expect(contentHashOf({ content: 'x', parts: [{ ['\uDC00k']: '\uDC00' }] })).to.equal(
        contentHashOf({ content: 'x', parts: [{ ['\uFFFDk']: '\uFFFD' }] }),
      );
      // A well-formed pair is left alone.
      expect(contentHashOf({ content: '\uD83D\uDE00' })).to.not.equal(contentHashOf({ content: '\uFFFD\uFFFD' }));
    });
  });

  describe('ingestion', () => {
    it('registers a durable conversation\'s questions and answers; a fork adds holders to the same contents', async () => {
      store.sessions.set('s1', { messages: turn('m1', 1000), projectId: 'p1' });
      store.sessions.set('s2', { messages: turn('m2', 1000).map((m) => ({ ...m })), projectId: 'p2' });
      expect(await ingestion.syncSession(ORG, 's1')).to.deep.include({ put: 2, removed: 0 });
      await ingestion.syncSession(ORG, 's2');
      expect(await registry.counts(ORG)).to.deep.equal({ parts: 2, holders: 4 });
      const keys = (await registry.holdersOfSession(ORG, 's1')).map((h) => h.contentKey);
      const rows = await registry.byContentKeys(ORG, keys);
      expect(rows.map((r) => r.holders.map((h) => `${h.sessionId}:${h.projectId}`))).to.deep.equal([
        ['s1:p1', 's2:p2'],
        ['s1:p1', 's2:p2'],
      ]);
      expect(rows.every((r) => r.registeredAt === 7 && r.partitionKey === `person:${OWNER}`)).to.equal(true);
    });

    it('review #8109: an erased member\'s words in a conversation another keeps are never registered again, in-flight rows included', async () => {
      const CAROL = '0000000000000000000000c1';
      const erased = new Set<string>();
      const asked: string[][] = [];
      ingestion = new PartIngestion(store, registry, (_org, ids) => {
        asked.push([...ids].sort());
        return Promise.resolve(new Set(ids.filter((id) => erased.has(id))));
      });
      const messages = turn('m1', 1000);
      messages[0]!.authorUserId = CAROL; // Carol asked in the owner's shared conversation
      store.sessions.set('s1', { messages });
      await ingestion.syncSession(ORG, 's1');
      expect((await registry.holdersOfSession(ORG, 's1')).map((h) => h.authorId).sort()).to.deep.equal([OWNER, CAROL].sort());
      // A sync that read Carol as live writes after her erasure ran: the next pass removes that row.
      erased.add(CAROL);
      expect(await ingestion.syncSession(ORG, 's1')).to.deep.include({ removed: 1 });
      expect((await registry.holdersOfSession(ORG, 's1')).map((h) => h.authorId)).to.deep.equal([OWNER]);
      // Erased: every later pass leaves her words out; the owner's answer stays.
      await registry.eraseAuthor(ORG, CAROL);
      expect(await ingestion.syncSession(ORG, 's1')).to.deep.include({ put: 1, removed: 0 }); // the owner's answer only
      expect(await registry.counts(ORG)).to.deep.equal({ parts: 1, holders: 1 });
      expect(asked.every((ids) => ids.length > 0)).to.equal(true);
      // Memory off registers nothing, but an erased member's holders still go (review of #8109).
      store.sessions.set('s2', { messages: turn('m2', 2000) });
      store.sessions.get('s2')!.messages[0]!.authorUserId = CAROL;
      erased.delete(CAROL);
      await ingestion.syncSession(ORG, 's2');
      store.sessions.get('s2')!.memoryOff = true;
      erased.add(CAROL);
      await ingestion.syncSession(ORG, 's2');
      expect((await registry.holdersOfSession(ORG, 's2')).map((h) => [h.authorId, h.suspended])).to.deep.equal([[OWNER, true]]);
    });

    it('an erased member\'s turn that names nobody goes too, though the conversation is another\'s now', async () => {
      const CAROL = '0000000000000000000000c1';
      const erased = new Set<string>();
      ingestion = new PartIngestion(store, registry, (_org, ids) => Promise.resolve(new Set(ids.filter((id) => erased.has(id)))));
      const messages = turn('m1', 1000);
      messages[0]!.authorUserId = CAROL;
      store.sessions.set('s1', { messages });
      await ingestion.syncSession(ORG, 's1');
      // Registered as Carol's; the row itself doesn't say so.
      delete messages[0]!.authorUserId;
      erased.add(CAROL);
      expect(await ingestion.syncSession(ORG, 's1')).to.deep.include({ removed: 1 });
      expect((await registry.holdersOfSession(ORG, 's1')).map((h) => h.messageId)).to.deep.equal(['m1a']);
    });

    it('a copied question that an edit gave its author during the sync keeps its entry', async () => {
      store.sessions.set('s1', { messages: turn('m1', 1000) });
      await ingestion.syncSession(ORG, 's1');
      const read = store.currentPartVersions.bind(store);
      let reads = 0;
      store.currentPartVersions = async (org, ids) => {
        reads += 1;
        const named = reads > 1;
        return (await read(org, ids)).map((v) =>
          v.messageId === 'm1q' ? { ...v, copied: true, ...(named ? { metadata: { partAuthorId: OWNER } } : {}) } : v,
        );
      };
      expect(await ingestion.syncSession(ORG, 's1')).to.deep.include({ removed: 0 });
      expect((await registry.holdersOfSession(ORG, 's1')).map((h) => h.messageId).sort()).to.deep.equal(['m1a', 'm1q']);
    });

    it('erasedAuthorsVia: a person the user store no longer has live is erased; a non-person id never is', async () => {
      const [live, gone] = ['0000000000000000000000d1', '0000000000000000000000d2'];
      const asked: string[][] = [];
      const erasedOf = erasedAuthorsVia(() => ({
        listLiveByIds: (_org: string, ids: string[]) => (asked.push(ids), Promise.resolve([{ _id: live }] as never)),
      }));
      expect([...(await erasedOf(ORG, [live, gone, 'agent:helper']))]).to.deep.equal([gone]);
      expect(asked).to.deep.equal([[live, gone]]);
      expect([...(await erasedOf(ORG, ['agent:helper']))]).to.deep.equal([]);
      expect(asked).to.have.length(1);
    });

    it('review #8109: a move, memory switch or delete committed between the session read and the put does not stand', async () => {
      // Both holders stay (an empty list would pass any every()), each with the newer state.
      const both = (held: Array<{ projectId: string | null; suspended: boolean }>, ok: (h: { projectId: string | null; suspended: boolean }) => boolean) =>
        held.length === 2 && held.every(ok);
      for (const [what, change, check] of [
        ['move', (x: FakeSession) => void (x.projectId = 'p2'), async () => both(await registry.holdersOfSession(ORG, 's1'), (h) => h.projectId === 'p2')],
        ['memory off', (x: FakeSession) => void (x.memoryOff = true), async () => both(await registry.holdersOfSession(ORG, 's1'), (h) => h.suspended)],
      ] as const) {
        registry = new InMemoryPartRegistry(() => 7);
        store = new FakeConversations();
        store.sessions.set('s1', { messages: turn('m1', 1000), projectId: 'p1' });
        const read = store.findHarnessSession.bind(store);
        let first = true;
        // The session changes right after this sync read it, before its put.
        store.findHarnessSession = async (id: string) => {
          const row = await read(id);
          if (first) {
            first = false;
            change(store.sessions.get('s1')!);
          }
          return row;
        };
        await new PartIngestion(store, registry).syncSession(ORG, 's1');
        expect(await check(), what).to.equal(true);
      }
    });

    it('review #8109: the text registered is the one its revision was read with, so an older text never takes a newer revision', async () => {
      store.sessions.set('s1', { messages: turn('m1', 1000, 'I live in Pune') });
      const list = store.listMessages.bind(store);
      // The message rows are read, then the question is edited (text and revision together) before the revisions are read.
      store.listMessages = (...args: Parameters<typeof list>) => {
        const rows = list(...args);
        const q = store.sessions.get('s1')!.messages[0]!;
        q.content = 'I live in Delhi';
        q.rev = 1;
        return rows;
      };
      await ingestion.syncSession(ORG, 's1');
      const [held] = (await registry.holdersOfSession(ORG, 's1')).filter((h) => h.messageId === 'm1q');
      expect([held!.contentRev, held!.contentHash]).to.deep.equal([1, contentHashOf({ content: 'I live in Delhi' })]);
    });

    it('review #8109: a conversation deleted after its rows were put loses its holders, and the sync counts them', async () => {
      store.sessions.set('s1', { messages: turn('m1', 1000) });
      let put: string[] = [];
      const deleting = new Proxy(registry, {
        get: (target, name) => {
          const value = Reflect.get(target, name) as unknown;
          if (name !== 'putHolders' || typeof value !== 'function') return typeof value === 'function' ? value.bind(target) : value;
          return async (...args: Parameters<InMemoryPartRegistry['putHolders']>) => {
            await target.putHolders(...args);
            put = args[1].map((r) => r.holder.messageId).sort();
            store.sessions.get('s1')!.deleted = true; // deleted just after this sync wrote its rows
          };
        },
      });
      const report = await new PartIngestion(store, deleting).syncSession(ORG, 's1');
      expect(put).to.deep.equal(['m1a', 'm1q']);
      expect(await registry.counts(ORG)).to.deep.include({ holders: 0 });
      expect(report.removed).to.equal(2);
    });

    it('review #8109: a state write from an older read that lands after a newer sync finished does not stand', async () => {
      store.sessions.set('s1', { messages: turn('m1', 1000) });
      await ingestion.syncSession(ORG, 's1');
      store.sessions.get('s1')!.memoryOff = true; // B reads memory off ...
      let first = true;
      const slow = new Proxy(registry, {
        get: (target, name) => {
          const value = Reflect.get(target, name) as unknown;
          if (name !== 'setSessionState' || typeof value !== 'function') return typeof value === 'function' ? value.bind(target) : value;
          return async (...args: Parameters<InMemoryPartRegistry['setSessionState']>) => {
            if (first) {
              first = false;
              // ... memory is turned on again, and another sync (the reconciler's) finishes before B's write lands.
              store.sessions.get('s1')!.memoryOff = false;
              await new PartIngestion(store, registry).syncSession(ORG, 's1');
            }
            return target.setSessionState(...args);
          };
        },
      });
      await new PartIngestion(store, slow).syncSession(ORG, 's1');
      expect((await registry.holdersOfSession(ORG, 's1')).map((h) => h.suspended)).to.deep.equal([false, false]);
    });

    it('review #8109: an older sync whose put lands after a newer one registered a moved time does not undo it', async () => {
      store.sessions.set('s1', { messages: turn('m1', 1000) });
      await ingestion.syncSession(ORG, 's1');
      let first = true;
      const slow = new Proxy(registry, {
        get: (target, name) => {
          const value = Reflect.get(target, name) as unknown;
          if (name !== 'putHolders' || typeof value !== 'function') return typeof value === 'function' ? value.bind(target) : value;
          return async (...args: Parameters<InMemoryPartRegistry['putHolders']>) => {
            if (first) {
              first = false;
              // The answer is regenerated with the same text at a new time (same revision); its own sync finishes first.
              store.sessions.get('s1')!.messages[1]!.at = 5000;
              await new PartIngestion(store, registry).syncSession(ORG, 's1');
            }
            return target.putHolders(...args);
          };
        },
      });
      store.sessions.get('s1')!.messages[0]!.content = 'I live in Delhi'; // something for the older sync to write
      store.sessions.get('s1')!.messages[0]!.rev = 1;
      await new PartIngestion(store, slow).syncSession(ORG, 's1');
      const answer = (await registry.holdersOfSession(ORG, 's1')).find((h) => h.messageId === 'm1a')!;
      const [row] = await registry.byContentKeys(ORG, [answer.contentKey]);
      expect(row!.saidAt).to.equal(5000);
    });

    it('review #8109: a session that keeps changing under a sync fails it (retried), never acknowledges an unchecked state', async () => {
      store.sessions.set('s1', { messages: turn('m1', 1000), projectId: 'p0' });
      await ingestion.syncSession(ORG, 's1');
      const read = store.findHarnessSession.bind(store);
      let n = 0;
      store.findHarnessSession = async (id: string) => {
        const row = await read(id);
        store.sessions.get('s1')!.projectId = `p${String((n += 1))}`; // moved again after every read
        return row;
      };
      let failed = false;
      await ingestion.syncSession(ORG, 's1').catch(() => (failed = true));
      expect(failed).to.equal(true);
    });

    it('review #8109: when one conversation of a batch fails, the others still check the state they wrote', async () => {
      store.sessions.set('a', { messages: turn('a', 1000), projectId: 'p1' });
      store.sessions.set('b', { messages: turn('b', 2000) });
      await ingestion.syncMany(ORG, [{ sessionId: 'a' }, { sessionId: 'b' }]);
      store.sessions.get('a')!.projectId = 'p2';
      const read = store.findHarnessSession.bind(store);
      let first = true;
      store.findHarnessSession = async (id: string) => {
        const row = await read(id);
        if (id === 'a' && first) {
          first = false;
          store.sessions.get('a')!.projectId = 'p3'; // moved again just after this sync read it
        }
        return row;
      };
      const list = store.listMessages.bind(store);
      store.listMessages = (sessionId: string, q: Parameters<typeof list>[1]) =>
        sessionId === 'b' ? Promise.reject(new ServiceUnavailableError('down')) : list(sessionId, q);
      let failed = false;
      await ingestion.syncMany(ORG, [{ sessionId: 'a' }, { sessionId: 'b' }]).catch(() => (failed = true));
      expect(failed).to.equal(true);
      const held = await registry.holdersOfSession(ORG, 'a');
      expect(held.length === 2 && held.every((h) => h.projectId === 'p3')).to.equal(true);
    });

    it('review #8109: a re-put that lands after its message was retired does not leave the holder behind', async () => {
      store.sessions.set('s1', { messages: turn('m1', 1000) });
      await ingestion.syncSession(ORG, 's1');
      let call = 0;
      const slow = new Proxy(registry, {
        get: (target, name) => {
          const value = Reflect.get(target, name) as unknown;
          if (name !== 'putHolders' || typeof value !== 'function') return typeof value === 'function' ? value.bind(target) : value;
          return async (...args: Parameters<InMemoryPartRegistry['putHolders']>) => {
            call += 1;
            if (call === 1) store.sessions.get('s1')!.messages[1]!.at = 5000; // moved after this sync read it: it re-puts
            if (call === 2) {
              // Before the re-put lands, the answer is retired and its own sync removes the holder.
              store.sessions.get('s1')!.messages[1]!.removed = true;
              await new PartIngestion(store, registry).syncSession(ORG, 's1');
            }
            return target.putHolders(...args);
          };
        },
      });
      store.sessions.get('s1')!.messages[0]!.content = 'I live in Delhi';
      store.sessions.get('s1')!.messages[0]!.rev = 1;
      await new PartIngestion(store, slow).syncSession(ORG, 's1');
      expect((await registry.holdersOfSession(ORG, 's1')).map((h) => h.messageId)).to.deep.equal(['m1q']);
    });

    it('a targeted change reads only its rows; a removed one leaves, the content row with it', async () => {
      store.sessions.set('s1', { messages: turn('m1', 1000) });
      await ingestion.syncSession(ORG, 's1');
      store.sessions.get('s1')!.messages[1]!.removed = true;
      expect(await ingestion.syncSession(ORG, 's1', ['m1a'])).to.deep.include({ put: 0, removed: 1 });
      expect(await registry.counts(ORG)).to.deep.equal({ parts: 1, holders: 1 });
    });

    it('a deleted, temporary, classic or fired conversation holds nothing; memory-off suspends without registering', async () => {
      for (const [id, over] of [
        ['d', { deleted: true }],
        ['t', { temporary: true }],
        ['c', { durable: false }],
        ['f', { origin: { kind: 'schedule' } }],
        ['o', { memoryOff: true }],
      ] as const) {
        store.sessions.set(id, { messages: turn(id, 1000), ...over });
        await ingestion.syncSession(ORG, id);
      }
      expect(await registry.counts(ORG)).to.deep.equal({ parts: 0, holders: 0 });
      store.sessions.set('x', { messages: turn('x', 5000) });
      await ingestion.syncSession(ORG, 'x');
      store.sessions.get('x')!.memoryOff = true;
      expect((await ingestion.syncSession(ORG, 'x')).restated).to.equal(2);
      expect((await registry.holdersOfSession(ORG, 'x')).every((h) => h.suspended)).to.equal(true);
      store.sessions.get('x')!.deleted = true;
      await ingestion.syncSession(ORG, 'x');
      expect(await registry.counts(ORG)).to.deep.equal({ parts: 0, holders: 0 });
    });
  });

  describe('the change consumer', () => {
    it('reads the outbox envelope, as text or object, and nothing else', () => {
      const payload = { orgId: ORG, sessionId: 's', kind: 'messages.added', messageIds: ['a', 7] };
      expect(changeOf(JSON.stringify({ eventType: 'conversation.changed', payload }))).to.deep.equal({ ...payload, messageIds: ['a'] });
      expect(changeOf({ eventType: 'conversation.changed', payload })?.sessionId).to.equal('s');
      for (const bad of ['{', null, { eventType: 'other', payload }, { eventType: 'conversation.changed', payload: { orgId: 1 } }]) {
        expect(changeOf(bad)).to.equal(null);
      }
    });

    it('applies a conversation\'s changes one after another; one that keeps failing is retried, parked as retry_exhausted, and the next goes on', async () => {
      const order: string[] = [];
      let fail = true;
      const slow = {
        syncMany: async (_org: string, targets: Array<{ sessionId: string; messageIds?: string[] }>) => {
          const [{ sessionId: session, messageIds: ids }] = targets as [{ sessionId: string; messageIds?: string[] }];
          order.push(`start ${session} ${ids?.join() ?? 'all'}`);
          await new Promise((r) => setTimeout(r, 5));
          if (fail && ids?.[0] === 'boom') throw new ServiceUnavailableError('store down');
          order.push(`end ${session}`);
          return [{ sessionId: session, report: { put: 0, removed: 0, restated: 0 } }];
        },
      } as unknown as PartIngestion;
      const consumer = new PartChangeConsumer(slow, () => ({}) as IMessageConsumer, silentHarnessLogger, 1, undefined, () => Promise.resolve());
      const message = (kind: string, ids: string[]) => ({
        key: 's',
        value: JSON.stringify({ eventType: 'conversation.changed', payload: { orgId: ORG, sessionId: 's', kind, messageIds: ids } }),
      });
      const first = consumer.handle(message('messages.added', ['boom']));
      while (order.length === 0) await new Promise((r) => setTimeout(r, 1)); // the first batch is being applied
      const second = consumer.handle(message('session.sharing', []));
      await first; // acknowledged: a broker consumer never sees it fail
      await second;
      // The batch's try, then PART_SYNC_ATTEMPTS tries on its own; the next change waits behind it.
      expect(order).to.deep.equal([...Array<string>(1 + PART_SYNC_ATTEMPTS).fill('start s boom'), 'start s all', 'end s']);
      fail = false;
      await consumer.handle(message('messages.added', ['boom']));
      expect(order.at(-1)).to.equal('end s');
    });

    it('poison is parked after one attempt and an outage after every retry, each counted as its own kind and logged without text', async () => {
      const parked: string[] = [];
      const lines: Array<[string, Record<string, unknown> | undefined]> = [];
      let attempts = 0;
      let failure: Error = new PartPoisonError('poison \uD83D row');
      const ingest = {
        syncMany: () => {
          attempts += 1;
          return Promise.reject(failure);
        },
      } as unknown as PartIngestion;
      const logger = { ...silentHarnessLogger, warn: (m: string, meta?: Record<string, unknown>) => void lines.push([m, meta]) };
      const consumer = new PartChangeConsumer(ingest, () => ({}) as IMessageConsumer, logger, 1, (kind, reason) => parked.push(`${kind}:${reason}`), () => Promise.resolve());
      const message = {
        key: 's',
        value: { eventType: 'conversation.changed', payload: { orgId: ORG, sessionId: 's', kind: 'messages.added', messageIds: ['m'] } },
      };
      await consumer.handle(message); // resolves: the broker acknowledges it and never delivers it again
      expect([attempts, parked]).to.deep.equal([1, ['poison:PartPoisonError']]);
      expect(lines.map(([m]) => m)).to.deep.equal(['memory_parts.change_parked']);
      // The line names the class, never the error's own text (which may quote the content).
      expect(JSON.stringify(lines)).to.not.include(failure.message);
      lines.length = 0;
      failure = new ServiceUnavailableError('Database is unavailable');
      attempts = 0;
      await consumer.handle(message);
      expect([attempts, parked.at(-1)]).to.deep.equal([1 + PART_SYNC_ATTEMPTS, 'retry_exhausted:ServiceUnavailableError']);
      expect(lines.map(([m]) => m)).to.deep.equal(['memory_parts.change_retry_exhausted']);
      expect(JSON.stringify(lines)).to.not.include(failure.message);
    });

    it('starts its consumers in the group and stops them', async () => {
      const calls: string[] = [];
      const fake = (i: number): IMessageConsumer =>
        ({
          connect: () => Promise.resolve(void calls.push(`connect ${i}`)),
          subscribe: (topics: string[]) => Promise.resolve(void calls.push(`subscribe ${i} ${topics.join()}`)),
          consume: () => Promise.resolve(),
          isConnected: () => true,
          disconnect: () => Promise.resolve(void calls.push(`disconnect ${i}`)),
        }) as unknown as IMessageConsumer;
      const consumer = new PartChangeConsumer(ingestion, fake, silentHarnessLogger, 2);
      await consumer.start();
      await consumer.start();
      await consumer.stop();
      expect(calls).to.deep.equal([
        'connect 0',
        'subscribe 0 conversation-changes',
        'connect 1',
        'subscribe 1 conversation-changes',
        'disconnect 0',
        'disconnect 1',
      ]);
    });

    it('a stop while a consumer is still connecting lets it go: it never subscribes or reads, and no other starts', async () => {
      const calls: string[] = [];
      let connected!: () => void;
      const gate = new Promise<void>((resolve) => (connected = resolve));
      let up = false;
      const fake = (i: number): IMessageConsumer =>
        ({
          connect: async () => {
            calls.push(`connect ${i}`);
            await gate;
            up = true;
          },
          subscribe: () => Promise.resolve(void calls.push(`subscribe ${i}`)),
          consume: () => Promise.resolve(void calls.push(`consume ${i}`)),
          isConnected: () => up,
          disconnect: () => Promise.resolve(void calls.push(`disconnect ${i}`)),
        }) as unknown as IMessageConsumer;
      const consumer = new PartChangeConsumer(ingestion, fake, silentHarnessLogger, 2);
      const started = consumer.start();
      const stopped = consumer.stop();
      connected();
      await Promise.all([started, stopped]);
      expect(calls).to.deep.equal(['connect 0', 'disconnect 0']);
    });

    it('a stop does not wait for ever on a setup that hangs, and the consumer is let go once that setup ends', async () => {
      const calls: string[] = [];
      let connected!: () => void;
      const gate = new Promise<void>((resolve) => (connected = resolve));
      const fake = (i: number): IMessageConsumer =>
        ({
          connect: async () => {
            calls.push(`connect ${i}`);
            await gate;
          },
          subscribe: () => Promise.resolve(void calls.push(`subscribe ${i}`)),
          consume: () => Promise.resolve(void calls.push(`consume ${i}`)),
          isConnected: () => false, // a connection that is down: disconnect must not depend on it
          disconnect: () => Promise.resolve(void calls.push(`disconnect ${i}`)),
        }) as unknown as IMessageConsumer;
      const consumer = new PartChangeConsumer(
        ingestion, fake, silentHarnessLogger, 2, undefined, undefined, undefined, undefined, 20,
      );
      const started = consumer.start();
      const outcome = await Promise.race([
        consumer.stop().then(() => 'stopped'),
        new Promise((resolve) => setTimeout(() => resolve('stop still waiting'), 1_000)),
      ]);
      expect(outcome).to.equal('stopped');
      expect(calls).to.deep.equal(['connect 0', 'disconnect 0']);
      connected();
      await started;
      expect(calls).to.deep.equal(['connect 0', 'disconnect 0', 'disconnect 0']);
    });

    it('a stop does not wait for ever on a disconnect that never settles: every consumer is still disconnected, and the bound is logged once', async () => {
      const calls: string[] = [];
      const lines: Array<[string, Record<string, unknown> | undefined]> = [];
      const fake = (i: number): IMessageConsumer =>
        ({
          connect: () => Promise.resolve(),
          subscribe: () => Promise.resolve(),
          consume: () => Promise.resolve(),
          isConnected: () => false,
          // A streams consumer whose read loop waits on a broker that is down: its disconnect never returns.
          disconnect: () => (calls.push(`disconnect ${i}`), new Promise<void>(() => undefined)),
        }) as unknown as IMessageConsumer;
      const logger = { ...silentHarnessLogger, warn: (m: string, meta?: Record<string, unknown>) => void lines.push([m, meta]) };
      const consumer = new PartChangeConsumer(
        ingestion, fake, logger, 2, undefined, undefined, undefined, undefined, 20,
      );
      await consumer.start();
      const outcome = await Promise.race([
        consumer.stop().then(() => 'stopped'),
        new Promise((resolve) => setTimeout(() => resolve('stop still waiting'), 1_000)),
      ]);
      expect(outcome).to.equal('stopped');
      expect(calls).to.deep.equal(['disconnect 0', 'disconnect 1']);
      expect(lines).to.deep.equal([
        ['memory_parts.consumer_stop_timed_out', { event: 'memory_parts.consumer_stop_timed_out', consumers: 2, waitMs: 20 }],
      ]);
    });

    it('one bound covers a start-up and a disconnect that both hang: the waits do not stack', async () => {
      const calls: string[] = [];
      const fake = (i: number): IMessageConsumer =>
        ({
          connect: () => (calls.push(`connect ${i}`), new Promise<void>(() => undefined)),
          subscribe: () => Promise.resolve(),
          consume: () => Promise.resolve(),
          isConnected: () => false,
          disconnect: () => (calls.push(`disconnect ${i}`), new Promise<void>(() => undefined)),
        }) as unknown as IMessageConsumer;
      const bound = 300;
      const consumer = new PartChangeConsumer(
        ingestion, fake, silentHarnessLogger, 2, undefined, undefined, undefined, undefined, bound,
      );
      const clock = sinon.useFakeTimers();
      try {
        void consumer.start();
        let stopped = false;
        void consumer.stop().then(() => (stopped = true));
        // Just past one bound (the second wait is a 0 ms timer). Two stacked waits would take 2 * bound.
        await clock.tickAsync(bound + 10);
        expect(stopped).to.equal(true);
      } finally {
        clock.restore();
      }
      expect(calls).to.deep.equal(['connect 0', 'disconnect 0']);
    });

    it('a stop cancels a batch waiting for the flush: nothing is applied after it', async () => {
      let synced = 0;
      const counting = { syncMany: async () => ((synced += 1), []) } as unknown as PartIngestion;
      const consumer = new PartChangeConsumer(counting, () => ({}) as IMessageConsumer, silentHarnessLogger, 1, undefined, () => Promise.resolve());
      const delivery = consumer.handle({
        key: 's',
        value: { eventType: 'conversation.changed', payload: { orgId: ORG, sessionId: 's', kind: 'messages.added', messageIds: ['m'] } },
      });
      await consumer.stop();
      await delivery.catch(() => undefined);
      await new Promise((resolve) => setTimeout(resolve, 30));
      expect(synced).to.equal(0);
    });

    it('applies one flush of batches from deliveries of different orgs, each under its own org', async () => {
      const OTHER = '0000000000000000000000b2';
      const seen: string[] = [];
      const recording = {
        syncMany: async (orgId: string, targets: Array<{ sessionId: string }>) => {
          seen.push(`${orgId}=${String(getCurrentOrgId())}`);
          return targets.map(({ sessionId }) => ({ sessionId, report: { put: 0, removed: 0, restated: 0 } }));
        },
      } as unknown as PartIngestion;
      const consumer = new PartChangeConsumer(recording, () => ({}) as IMessageConsumer, silentHarnessLogger, 1, undefined, () => Promise.resolve());
      const change = (orgId: string) => ({ orgId, sessionId: `s-${orgId}`, kind: 'messages.added', messageIds: ['m'] }) as never;
      const asOrg = <T>(orgId: string, fn: () => T) =>
        runWithOrgContext(makeOrgContext({ orgId, userId: null, kind: 'job', source: 'job:test' }), fn);
      await Promise.all([asOrg(ORG, () => consumer.apply(change(ORG))), asOrg(OTHER, () => consumer.apply(change(OTHER)))]);
      expect(seen.sort()).to.deep.equal([`${ORG}=${ORG}`, `${OTHER}=${OTHER}`].sort());
    });
  });

  describe('the part reconciler', () => {
    const reconciler = (orgs = [ORG], lease = ALWAYS, orgDeleted: (orgId: string) => Promise<boolean> = () => Promise.resolve(false)) =>
      new PartReconciler({
        ingestion,
        registry,
        conversations: store,
        orgs: () => Promise.resolve(orgs),
        orgDeleted,
        lease,
        holderId: 'h',
        logger: silentHarnessLogger,
      });

    it('repairs dropped changes and a rewrite at the same revision, and removes conversations the store no longer has', async () => {
      store.sessions.set('a', { messages: turn('a', 1000) });
      store.sessions.set('b', { messages: turn('b', 2000) });
      await ingestion.syncSession(ORG, 'a');
      await ingestion.syncSession(ORG, 'b');
      store.sessions.set('c', { messages: turn('c', 3000) }); // its change row was dropped
      store.sessions.get('a')!.messages[1]!.content = 'rewritten by rolled-back code'; // same revision, no change row
      store.sessions.delete('b'); // hard-deleted past the repository
      const report = await reconciler().tick();
      expect(report).to.deep.equal({ sessions: 3, put: 4, removed: 2, skipped: 0, erasedOrgs: 0 });
      const a = await registry.holdersOfSession(ORG, 'a');
      expect(a.find((h) => h.messageId === 'aa')!.contentHash).to.equal(contentHashOf({ content: 'rewritten by rolled-back code' }));
      expect(await registry.counts(ORG)).to.deep.equal({ parts: 4, holders: 4 });
    });

    it('Q10: runs one pass as the process starts, so a conversation restored while it was down registers then', async () => {
      store.sessions.set('restored', { messages: turn('r', 1000) }); // written by the offline restore: no change row
      const r = reconciler();
      r.start(60 * 60 * 1000);
      for (let i = 0; i < 50 && (await registry.counts(ORG)).holders === 0; i += 1) await new Promise((x) => setTimeout(x, 5));
      await r.stop();
      expect(await registry.counts(ORG)).to.deep.equal({ parts: 2, holders: 2 });
    });

    describe('a stop during a pass, which comes before running answers are saved', () => {
      /** A pass over `a` and `b` that is held at `a` until `release`. */
      const held = async (chatNodes?: ConstructorParameters<typeof PartReconciler>[0]['chatNodes']) => {
        store.sessions.set('a', { messages: turn('a', 1000) });
        store.sessions.set('b', { messages: turn('b', 2000) });
        const at: string[] = [];
        let release = (): void => undefined;
        const gate = new Promise<void>((resolve) => (release = resolve));
        const released: string[] = [];
        const r = new PartReconciler({
          ingestion: Object.assign(Object.create(ingestion) as PartIngestion, {
            syncSession: async (org: string, s: string) => {
              at.push(s);
              await gate;
              return ingestion.syncSession(org, s);
            },
          }),
          registry,
          conversations: store,
          orgs: () => Promise.resolve([ORG]),
          orgDeleted: () => Promise.resolve(false),
          lease: { ...ALWAYS, release: (name: string) => Promise.resolve(void released.push(name)) },
          holderId: 'h',
          logger: silentHarnessLogger,
          chatNodes,
        });
        const pass = r.tick();
        for (let i = 0; i < 50 && at.length === 0; i += 1) await new Promise((x) => setImmediate(x));
        return { r, pass, at, release, released };
      };

      it('starts no chat-node traversal for the org it stopped in: the next pass has it', async () => {
        const traversed: string[] = [];
        const { r, pass, release } = await held({
          reconcileOrg: (org: string) => Promise.resolve((traversed.push(org), { put: 0, removed: 0 })),
          eraseOrg: () => Promise.resolve(0),
        });
        const stopped = r.stop();
        release();
        await stopped;
        await pass;
        expect(traversed).to.deep.equal([]);
      });

      it('ends after the conversation it is at, and starts no other pass', async () => {
        const { r, pass, at, release } = await held();
        const stopped = r.stop();
        r.reconcileSoon(ORG);
        release();
        await stopped;
        await pass;
        expect(at).to.deep.equal(['a']);
        expect(await registry.counts(ORG)).to.deep.equal({ parts: 2, holders: 2 });
        expect(await r.tick()).to.equal(null);
      });

      /** Runs `stop()` on a fake clock: whether it is still waiting just before 2 s, and that it ends at 2 s. */
      const stopAtLimit = async (r: PartReconciler): Promise<boolean> => {
        const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
        try {
          let ended = false;
          const stopped = r.stop().then(() => (ended = true));
          await clock.tickAsync(1_999);
          const waiting = !ended;
          await clock.tickAsync(1);
          await stopped;
          return waiting;
        } finally {
          clock.restore();
        }
      };

      it('waits two seconds for a store that never answers, and still asks for the lease to be given up', async () => {
        const { r, released } = await held();
        expect(await stopAtLimit(r)).to.equal(true);
        expect(released).to.deep.equal(['memory-part-reconciler']);
      });

      const reconciler = (over: Partial<ConstructorParameters<typeof PartReconciler>[0]>) =>
        new PartReconciler({
          ingestion,
          registry,
          conversations: store,
          orgs: () => Promise.resolve([ORG]),
          orgDeleted: () => Promise.resolve(false),
          lease: ALWAYS,
          holderId: 'h',
          logger: silentHarnessLogger,
          ...over,
        });

      it('waits no longer when the lease store never answers either', async () => {
        const r = reconciler({ lease: { ...ALWAYS, release: () => new Promise(() => undefined) } });
        expect(await stopAtLimit(r)).to.equal(true);
      });

      it('gives a lease back that came only after the stop', async () => {
        const released: string[] = [];
        let grant: (held: boolean) => void = () => undefined;
        const r = reconciler({
          lease: {
            ...ALWAYS,
            tryAcquire: () => new Promise<boolean>((resolve) => (grant = resolve)),
            release: (name: string) => Promise.resolve(void released.push(name)),
          },
        });
        const pass = r.tick();
        await stopAtLimit(r);
        grant(true);
        expect(await pass).to.equal(null);
        expect(released).to.have.length(2);
      });

      it('ends while removed orgs are swept, before the next one and before any conversation', async () => {
        store.sessions.set('a', { messages: turn('a', 1000) });
        const asked: string[] = [];
        let answer = (): void => undefined;
        const r = reconciler({
          registry: Object.assign(Object.create(registry) as typeof registry, {
            orgs: () => Promise.resolve(['gone-1', 'gone-2']),
          }),
          orgDeleted: (org: string) => {
            asked.push(org);
            return new Promise<boolean>((resolve) => (answer = () => resolve(false)));
          },
        });
        const pass = r.tick();
        for (let i = 0; i < 50 && asked.length === 0; i += 1) await new Promise((x) => setImmediate(x));
        const stopped = r.stop();
        answer();
        await stopped;
        await pass;
        expect(asked).to.deep.equal(['gone-1']);
        expect(await registry.counts(ORG)).to.deep.equal({ parts: 0, holders: 0 });
      });
    });

    it('one conversation that cannot be processed is skipped and logged; the rest of its org is reconciled', async () => {
      store.sessions.set('a', { messages: turn('a', 1000) });
      store.sessions.set('b', { messages: turn('b', 2000) });
      const skipping = new PartReconciler({
        ingestion: Object.assign(Object.create(ingestion) as PartIngestion, {
          syncSession: (org: string, s: string) => (s === 'a' ? Promise.reject(new TypeError('poison')) : ingestion.syncSession(org, s)),
        }),
        registry,
        conversations: store,
        orgs: () => Promise.resolve([ORG]),
        orgDeleted: () => Promise.resolve(false),
        lease: ALWAYS,
        holderId: 'h',
        logger: silentHarnessLogger,
      });
      expect(await skipping.reconcileOrg(ORG)).to.deep.equal({ sessions: 1, put: 2, removed: 0, skipped: 1, erasedOrgs: 0 });
      expect((await registry.holdersOfSession(ORG, 'b')).length).to.equal(2);
    });

    it('QA-P3-5: removes the registry rows of an org that no longer exists (erased by a node without the registry)', async () => {
      store.sessions.set('a', { messages: turn('a', 1000) });
      await ingestion.syncSession(ORG, 'a');
      const GONE = '0000000000000000000000ff';
      const part = registrationOf('g', OWNER, { messageId: 'gm', messageType: 'user_query', content: 'gone', createdAt: 1 }, {
        contentRev: 0, suspended: false, projectId: null, agentKey: null,
      })!;
      await registry.putHolders(GONE, [part]);
      const deleted = (orgId: string) => Promise.resolve(orgId === GONE);
      const report = await reconciler([ORG], ALWAYS, deleted).tick();
      expect(report?.erasedOrgs).to.equal(1);
      expect(await registry.counts(GONE)).to.deep.equal({ parts: 0, holders: 0 });
      expect(await registry.counts(ORG)).to.deep.equal({ parts: 2, holders: 2 });
      // A pass asked for named orgs only (after a bulk operation) sweeps nothing.
      await registry.putHolders(GONE, [part]);
      expect((await reconciler([ORG], ALWAYS, deleted).tick([ORG]))?.erasedOrgs).to.equal(0);
    });

    it('QA-P3-10: an org missing from the active list is erased only when its own record says it is deleted; a failed lookup erases nothing', async () => {
      const ORG2 = '0000000000000000000000a2';
      const part = (org: string) =>
        registrationOf(`s-${org}`, OWNER, { messageId: `m-${org}`, messageType: 'user_query', content: org, createdAt: 1 }, {
          contentRev: 0, suspended: false, projectId: null, agentKey: null,
        })!;
      await registry.putHolders(ORG, [part(ORG)]);
      await registry.putHolders(ORG2, [part(ORG2)]);
      // A short active list (an empty one here) with both orgs live by their own records: nothing is erased.
      expect((await reconciler([], ALWAYS, () => Promise.resolve(false)).tick())?.erasedOrgs).to.equal(0);
      // The lookup fails: an outage is not a deletion.
      expect((await reconciler([], ALWAYS, () => Promise.reject(new Error('store down'))).tick())?.erasedOrgs).to.equal(0);
      expect(await registry.orgs()).to.deep.equal([ORG, ORG2].sort());
    });

    it('does nothing without the lease, one pass at a time, and a failing org does not stop the others', async () => {
      expect(await reconciler([ORG], { tryAcquire: () => Promise.resolve(false), release: () => Promise.resolve() }).tick()).to.equal(null);
      const r = reconciler(['bad', ORG]);
      const broken = new PartIngestion(
        Object.assign(Object.create(store) as PartSourceStore, { findHarnessSession: () => Promise.reject(new Error('down')) }),
        registry,
      );
      store.sessions.set('a', { messages: turn('a', 1000) });
      const flaky = new PartReconciler({
        ingestion: Object.assign(Object.create(ingestion) as PartIngestion, {
          syncSession: (org: string, s: string) => (org === 'bad' ? broken.syncSession(org, s) : ingestion.syncSession(org, s)),
        }),
        registry,
        conversations: store,
        orgs: () => Promise.resolve(['bad', ORG]),
        orgDeleted: () => Promise.resolve(false),
        lease: ALWAYS,
        holderId: 'h',
        logger: silentHarnessLogger,
      });
      const [one, two] = await Promise.all([flaky.tick(), flaky.tick()]);
      expect(two).to.equal(null);
      expect(one).to.deep.equal({ sessions: 1, put: 2, removed: 0, skipped: 1, erasedOrgs: 0 });
      r.reconcileSoon(ORG);
      r.start(60_000);
      await r.stop();
    });
  });

  it('a person\'s and an org\'s erasure take the registry\'s rows with their memories', async () => {
    store.sessions.set('a', { messages: turn('a', 1000) });
    await ingestion.syncSession(ORG, 'a');
    const memories = {
      eraseUser: () => Promise.resolve(1),
      eraseOrg: () => Promise.resolve(1),
      eraseAgent: () => Promise.resolve(3),
    };
    const eraser = withMemoryParts(memories, registry);
    expect(await eraser.eraseAgent(ORG, 'k')).to.equal(3);
    expect(await eraser.eraseUser(ORG, OWNER)).to.equal(3);
    expect(await registry.counts(ORG)).to.deep.equal({ parts: 0, holders: 0 });
    await ingestion.syncSession(ORG, 'a');
    expect(await eraser.eraseOrg(ORG)).to.equal(3);
    expect(await registry.counts(ORG)).to.deep.equal({ parts: 0, holders: 0 });
  });
});
