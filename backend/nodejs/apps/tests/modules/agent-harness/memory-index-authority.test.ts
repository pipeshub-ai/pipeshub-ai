/**
 * MEM-V2 V1.3 wiring in one process: what a parts-layer write marks for the memory index, the wake-up it sends, and
 * what the projector's authority gives for a partition (fresh text, both speakers, dated). The feed's own rules on both
 * document stores are `support/memory-index-feed-contract.ts`.
 */
import { expect } from 'chai';
import type {
  HarnessSessionRow,
  MessageDto,
  PartVersionDto,
} from '../../../src/libs/repositories/conversation/types';
import type { NewOutboxEvent } from '../../../src/libs/repositories/outbox/types';
import { BrokerTopic } from '../../../src/libs/types/messaging.types';
import { InMemoryPartRegistry } from '../../../src/modules/agent-harness/adapters/in-memory-part-registry';
import { InMemoryMemoryIndexFeed } from '../../../src/modules/agent-harness/adapters/in-memory-memory-index-feed';
import {
  PartIngestion,
  type PartSourceStore,
} from '../../../src/modules/agent-harness/application/memory-parts/part-ingestion';
import { MemoryIndexAuthority } from '../../../src/modules/agent-harness/application/memory-index/memory-index-authority';
import { MemoryIndexMarks } from '../../../src/modules/agent-harness/application/memory-index/memory-index-marks';
import { withMemoryParts } from '../../../src/modules/agent-harness/application/memory-parts/part-erasure';
import {
  changedContents,
  MEMORY_INDEX_WAKE,
} from '../../../src/modules/agent-harness/domain/memory-index';
import type { StoredHolder } from '../../../src/modules/agent-harness/ports/part-registry';

const ORG = '0000000000000000000000a1';
const OWNER = '0000000000000000000000b1';
const PERSON = `person:${OWNER}`;

interface FakeMessage {
  id: string;
  type: string;
  content: string;
  at: number;
  rev: number;
}
interface FakeSession {
  deleted?: boolean;
  memoryOff?: boolean;
  messages: FakeMessage[];
}

class FakeConversations implements PartSourceStore {
  readonly sessions = new Map<string, FakeSession>();

  findHarnessSession(id: string): Promise<HarnessSessionRow | null> {
    const s = this.sessions.get(id);
    if (s === undefined) return Promise.resolve(null);
    return Promise.resolve({
      session: { _id: id, orgId: ORG, userId: OWNER, initiator: OWNER, isDeleted: s.deleted === true, isTemporary: false },
      sessionType: 'chat',
      nextSeq: 0,
      harnessVersion: 'durable-v1' as const,
      ...(s.memoryOff === true ? { memoryOff: true as const } : {}),
    });
  }

  private dto(sessionId: string, m: FakeMessage, seq: number): MessageDto {
    return {
      _id: m.id,
      sessionId,
      orgId: ORG,
      seq,
      messageType: m.type as MessageDto['messageType'],
      content: m.content,
      createdAt: new Date(m.at),
    };
  }

  listMessages(sessionId: string, q: { afterSeq?: number; limit?: number }) {
    const rows = (this.sessions.get(sessionId)?.messages ?? [])
      .map((m, seq) => ({ m, seq }))
      .filter(({ seq }) => seq > (q.afterSeq ?? -1))
      .slice(0, q.limit ?? 1000)
      .map(({ m, seq }) => ({ dto: this.dto(sessionId, m, seq) }));
    return Promise.resolve(rows);
  }

  findMessage(sessionId: string, _orgId: string, messageId: string) {
    const s = this.sessions.get(sessionId);
    const seq = s?.messages.findIndex((m) => m.id === messageId) ?? -1;
    return Promise.resolve(seq >= 0 ? this.dto(sessionId, s!.messages[seq]!, seq) : null);
  }

  currentPartVersions(_orgId: string, ids: readonly string[]): Promise<PartVersionDto[]> {
    const out: PartVersionDto[] = [];
    for (const [sessionId, s] of this.sessions)
      for (const m of s.messages) {
        if (!ids.includes(m.id) || s.deleted === true) continue;
        out.push({
          messageId: m.id,
          sessionId,
          contentRev: m.rev,
          content: m.content,
          messageType: m.type,
          createdAt: m.at,
          removed: false,
          session: {
            live: true,
            temporary: false,
            memoryOn: s.memoryOff !== true,
            ownerId: OWNER,
            agentKey: null,
            projectId: null,
            audience: { owner: OWNER, shareUsers: [], shareTeams: [] },
          },
        });
      }
    return Promise.resolve(out);
  }
}

const turn = (id: string, at: number, q: string, a: string): FakeMessage[] => [
  { id: `${id}q`, type: 'user_query', content: q, at, rev: 0 },
  { id: `${id}a`, type: 'bot_response', content: a, at: at + 1, rev: 0 },
];

const holder = (over: Partial<StoredHolder>): StoredHolder => ({
  sessionId: 's',
  messageId: 'm',
  contentKey: 'k1',
  partVersionId: 'pv',
  partKind: 'user',
  contentRev: 0,
  contentHash: 'h',
  authorId: 'alice',
  suspended: false,
  projectId: null,
  agentKey: null,
  ...over,
});

describe('memory index wiring (MEM-V2 V1.3)', () => {
  let store: FakeConversations;
  let registry: InMemoryPartRegistry;
  let feed: InMemoryMemoryIndexFeed;
  let outbox: NewOutboxEvent[];
  let ingestion: PartIngestion;
  let authority: MemoryIndexAuthority;
  const erased = new Set<string>();
  let orgDeleted: boolean;

  beforeEach(() => {
    store = new FakeConversations();
    feed = new InMemoryMemoryIndexFeed();
    outbox = [];
    erased.clear();
    orgDeleted = false;
    const marks = new MemoryIndexMarks(feed, {
      append: (event) => {
        outbox.push(event);
        return Promise.resolve();
      },
    });
    registry = new InMemoryPartRegistry(() => 7, marks);
    ingestion = new PartIngestion(store, registry);
    authority = new MemoryIndexAuthority({
      registry,
      conversations: store,
      feed,
      erasedAuthors: (_org, ids) => Promise.resolve(new Set(ids.filter((id) => erased.has(id)))),
      orgDeleted: () => Promise.resolve(orgDeleted),
      deletedOrgs: () => Promise.resolve([]),
    });
  });

  describe('changedContents', () => {
    it('names both sides of a holder that was added, removed, moved to other words or suspended, by partition', () => {
      const before = [holder({ messageId: 'a', contentKey: 'k1' }), holder({ messageId: 'b', contentKey: 'k2' }), holder({ messageId: 'c', contentKey: 'k3' })];
      const after = [
        holder({ messageId: 'a', contentKey: 'k1' }),
        holder({ messageId: 'b', contentKey: 'k2b' }),
        holder({ messageId: 'd', contentKey: 'k4', authorId: 'bob' }),
      ];
      expect(Object.fromEntries(changedContents(before, after))).to.deep.equal({
        'person:alice': ['k2', 'k2b', 'k3'],
        'person:bob': ['k4'],
      });
      expect(changedContents(before, before).size).to.equal(0);
      expect(Object.fromEntries(changedContents([holder({})], [holder({ suspended: true })]))).to.deep.equal({ 'person:alice': ['k1'] });
      // A move between projects changes no content: the index is not told.
      expect(changedContents([holder({})], [holder({ projectId: 'p' })]).size).to.equal(0);
    });
  });

  describe('marks and wake-ups', () => {
    it('a new turn marks both speakers in the person partition and sends one signed-shape wake-up naming the partition only', async () => {
      store.sessions.set('s1', { messages: turn('t1', 1_000, 'I moved to Pune', 'Noted, Pune.') });
      await ingestion.syncSession(ORG, 's1');
      const page = await feed.since(ORG, PERSON, 0, 10);
      expect(page?.seq).to.equal(1);
      expect(page?.contentKeys).to.have.length(2);
      expect(outbox).to.have.length(1);
      expect(outbox[0]!.topic).to.equal(BrokerTopic.MEMORY_INDEX_EVENTS);
      expect(JSON.parse(outbox[0]!.value)).to.deep.equal({ eventType: MEMORY_INDEX_WAKE, payload: { orgId: ORG, partitionKey: PERSON } });
      expect(outbox[0]!.value).to.not.include('Pune');
    });

    it('a sync that changes nothing marks nothing; memory-off and a deleted conversation mark what they took away', async () => {
      store.sessions.set('s1', { messages: turn('t1', 1_000, 'q', 'a') });
      await ingestion.syncSession(ORG, 's1');
      await ingestion.syncSession(ORG, 's1');
      expect(await feed.seq(ORG, PERSON)).to.equal(1);
      store.sessions.get('s1')!.memoryOff = true;
      await ingestion.syncSession(ORG, 's1');
      expect(await feed.seq(ORG, PERSON)).to.equal(2);
      expect((await feed.since(ORG, PERSON, 1, 10))?.contentKeys).to.have.length(2);
      store.sessions.get('s1')!.deleted = true;
      await ingestion.syncSession(ORG, 's1');
      expect(await feed.seq(ORG, PERSON)).to.equal(3);
    });

    it("a conversation's erasure marks the contents it removed; a person's erasure resets their partition", async () => {
      store.sessions.set('s1', { messages: turn('t1', 1_000, 'q', 'a') });
      await ingestion.syncSession(ORG, 's1');
      expect(await registry.removeHolders(ORG, 's1')).to.equal(2);
      expect((await feed.since(ORG, PERSON, 1, 10))?.contentKeys).to.have.length(2);
      const eraser = withMemoryParts(
        { eraseUser: () => Promise.resolve(0), eraseOrg: () => Promise.resolve(0), eraseAgent: () => Promise.resolve(0) },
        registry,
      );
      await eraser.eraseUser(ORG, OWNER);
      expect(await feed.since(ORG, PERSON, 2, 10)).to.equal(null);
      expect(JSON.parse(outbox.at(-1)!.value).payload).to.deep.equal({ orgId: ORG, partitionKey: PERSON });
    });
  });

  describe('the authority', () => {
    it("gives a partition's contents with the text read now, its speaker and the time said, and lists their versions", async () => {
      store.sessions.set('s1', { messages: [...turn('t1', 1_000, 'I moved to Pune', 'Noted.'), ...turn('t2', 2_000, 'Back in Delhi', 'OK.')] });
      await ingestion.syncSession(ORG, 's1');
      const listing = await authority.list(ORG, PERSON, null, 500);
      expect(listing.seq).to.equal(1);
      expect(listing.nextCursor).to.equal(null);
      const ids = Object.keys(listing.versions);
      expect(ids).to.have.length(4);
      const items = await authority.read(ORG, PERSON, ids);
      expect(items.map((i) => [i.text, i.speaker, i.saidAt]).sort()).to.deep.equal([
        ['Back in Delhi', 'user', 2_000],
        ['I moved to Pune', 'user', 1_000],
        ['Noted.', 'assistant', 1_001],
        ['OK.', 'assistant', 2_001],
      ]);
      for (const item of items) expect(item.version).to.equal(listing.versions[item.itemId]);
      expect(await authority.read(ORG, 'person:someone-else', ids)).to.deep.equal([]);
      expect(await authority.read('0000000000000000000000a2', PERSON, ids)).to.deep.equal([]);
    });

    it('pages a listing by key, and its sequence is read before it', async () => {
      store.sessions.set('s1', { messages: [...turn('t1', 1_000, 'a', 'b'), ...turn('t2', 2_000, 'c', 'd')] });
      await ingestion.syncSession(ORG, 's1');
      const first = await authority.list(ORG, PERSON, null, 3);
      expect(Object.keys(first.versions)).to.have.length(3);
      const rest = await authority.list(ORG, PERSON, first.nextCursor, 3);
      expect(rest.nextCursor).to.equal(null);
      expect(Object.keys({ ...first.versions, ...rest.versions })).to.have.length(4);
    });

    it('gives nothing of memory-off conversations, or of a message rewritten since it was registered', async () => {
      store.sessions.set('s1', { messages: turn('t1', 1_000, 'secret plan', 'ok') });
      await ingestion.syncSession(ORG, 's1');
      const ids = Object.keys((await authority.list(ORG, PERSON, null, 500)).versions);
      store.sessions.get('s1')!.messages[0]!.content = 'edited words';
      expect((await authority.read(ORG, PERSON, ids)).map((i) => i.text)).to.deep.equal(['ok']);
      store.sessions.get('s1')!.memoryOff = true;
      await ingestion.syncSession(ORG, 's1');
      expect(await authority.read(ORG, PERSON, ids)).to.deep.equal([]);
      expect((await authority.list(ORG, PERSON, null, 500)).versions).to.deep.equal({});
    });

    it('names the partitions, the owners still there, and the orgs', async () => {
      store.sessions.set('s1', { messages: turn('t1', 1_000, 'q', 'a') });
      await ingestion.syncSession(ORG, 's1');
      expect(await authority.partitions(ORG)).to.deep.equal([PERSON]);
      expect(await authority.orgs()).to.deep.equal([ORG]);
      expect(await authority.existing(ORG, [PERSON, 'team:x'])).to.deep.equal([PERSON]);
      erased.add(OWNER);
      expect(await authority.existing(ORG, [PERSON])).to.deep.equal([]);
    });

    it('still names an org whose last conversation went: its index may hold what that conversation said', async () => {
      store.sessions.set('s1', { messages: turn('t1', 1_000, 'q', 'a') });
      await ingestion.syncSession(ORG, 's1');
      store.sessions.get('s1')!.deleted = true;
      await ingestion.syncSession(ORG, 's1');
      expect(await registry.orgs()).to.deep.equal([]);
      expect(await authority.orgs()).to.deep.equal([ORG]);
    });

    it('a deleted org has no change to index, although its chats are still stored, and has them again once restored', async () => {
      store.sessions.set('s1', { messages: turn('t1', 1_000, 'q', 'a') });
      await ingestion.syncSession(ORG, 's1');
      const changes = await authority.changes(ORG, PERSON, 0);
      expect(changes?.contentKeys).to.have.length(2);
      orgDeleted = true;
      expect(await authority.changes(ORG, PERSON, 0)).to.deep.equal({ seq: 0, contentKeys: [] });
      // Refused, not "nothing": a pass already running must not record that the org has no part.
      for (const read of [authority.list(ORG, PERSON, null, 10), authority.read(ORG, PERSON, changes?.contentKeys ?? [])])
        expect(await read.then(() => null, (error: Error) => error.message)).to.contain('deleted');
      orgDeleted = false;
      expect(await authority.changes(ORG, PERSON, 0)).to.deep.equal(changes);
    });

    it('an unreadable store throws, never "nothing"', async () => {
      store.sessions.set('s1', { messages: turn('t1', 1_000, 'q', 'a') });
      await ingestion.syncSession(ORG, 's1');
      const ids = Object.keys((await authority.list(ORG, PERSON, null, 500)).versions);
      store.currentPartVersions = () => Promise.reject(new Error('down'));
      let failed = false;
      await authority.read(ORG, PERSON, ids).catch(() => (failed = true));
      expect(failed).to.equal(true);
    });
  });
});
