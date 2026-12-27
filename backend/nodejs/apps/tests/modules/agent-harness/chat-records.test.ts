/**
 * ChatRecords over a fake store: paging past one page, and what the store's later batched read decides. The store
 * behaviour itself is the shared contract `stores/contract/chat-records.contract.ts` (MongoDB and PostgreSQL).
 */
import { expect } from 'chai';
import { ChatRecords, chatMemoryAllowance, type ChatMemoryAllowance, type ChatRecordStore } from '../../../src/modules/agent-harness/application/chat-records';
import { MEMORY_OFF, PERSONAL_MEMORY } from '../../../src/modules/agent-harness/domain/memory';
import { contentHashOf, partVersionIdOf } from '../../../src/modules/agent-harness/domain/memory-parts';
import { PartVersionsUnsettledError, type HarnessSessionRow, type MessageRow, type PartVersionDto } from '../../../src/libs/repositories/conversation/types';

const SESSION = 's1';
const audience = { owner: 'u1', shareUsers: [], shareTeams: [] };
const ALLOW: ChatMemoryAllowance = { allows: async () => true };

function store(count: number, over: Partial<PartVersionDto['session']> = {}): ChatRecordStore & { pages: number } {
  const rows: MessageRow[] = Array.from({ length: count }, (_, i) => ({
    dto: { _id: `m${String(i)}`, sessionId: SESSION, orgId: 'o1', seq: i + 1, messageType: i % 2 ? 'bot_response' : 'user_query', content: `t${String(i)}` },
  }));
  const fake = {
    pages: 0,
    findHarnessSession: async () =>
      ({ session: { _id: SESSION, orgId: 'o1', userId: 'u1', initiator: 'u1', rev: 7, lastActivityAt: 9, createdAt: new Date(5) }, sessionType: 'chat', nextSeq: count, harnessVersion: 'durable-v1' }) as HarnessSessionRow,
    listMessages: async (_id: string, q: { limit?: number; afterSeq?: number }) => {
      fake.pages += 1;
      return rows.filter((r) => r.dto.seq > (q.afterSeq ?? 0)).slice(0, q.limit);
    },
    currentSessionStates: async (_org: string, ids: readonly string[]) =>
      ids.map((sessionId) => ({ sessionId, live: true, temporary: false, memoryOn: true, ownerId: 'u1', agentKey: null, projectId: null, audience, projectVisibility: null, rev: 7, sessionType: 'chat', ...over })),
    currentPartVersions: async (_org: string, ids: readonly string[]) =>
      ids.map((messageId) => ({
        messageId, sessionId: SESSION, contentRev: 0, removed: false,
        session: { live: true, temporary: false, memoryOn: true, ownerId: 'u1', agentKey: null, projectId: null, audience, ...over },
      })),
  };
  return fake as unknown as ChatRecordStore & { pages: number };
}

describe('ChatRecords', () => {
  it('reads every part of a long conversation, page by page (twice: the text is read between two revision reads)', async () => {
    const s = store(450);
    const record = await new ChatRecords(s, ALLOW).resolve('o1', `chat:${SESSION}`);
    expect(record?.blocks).to.have.length(450);
    expect(s.pages).to.equal(6);
    expect(record).to.deep.include({ rev: 7, lastActivityAt: 9, createdAt: 5, chatKind: 'default', projectVisibility: null });
  });

  it('the latest state read decides: memory turned off or the chat deleted between the reads means no record; a chat with no part yet is a record with no block', async () => {
    expect(await new ChatRecords(store(2, { memoryOn: false }), ALLOW).resolve('o1', `chat:${SESSION}`)).to.equal(null);
    expect(await new ChatRecords(store(2, { live: false }), ALLOW).resolve('o1', `chat:${SESSION}`)).to.equal(null);
    expect((await new ChatRecords(store(0), ALLOW).resolve('o1', `chat:${SESSION}`))?.blocks).to.deep.equal([]);
  });

  it('N citations of one chat cost one read of it; other kinds read nothing', async () => {
    const s = store(4);
    let sessionReads = 0;
    const find = s.findHarnessSession.bind(s);
    s.findHarnessSession = (...args: Parameters<typeof find>) => { sessionReads += 1; return find(...args); };
    const cite = (i: number) => ({ sourceKind: 'chat', recordId: `chat:${SESSION}`, blockId: partVersionIdOf(SESSION, `m${String(i)}`, i % 2 ? 'answer' : 'user', 0, contentHashOf({ content: `t${String(i)}` })) });
    const got = await new ChatRecords(s, ALLOW).resolveCitations('o1', [
      cite(0), cite(1), cite(2), cite(3), { sourceKind: 'indexed', recordId: 'r1', blockId: 'b' }, { ...cite(0), blockId: 'gone' },
    ]);
    expect([sessionReads, s.pages]).to.deep.equal([1, 2]);
    expect(got.map((g) => g?.block?.messageId ?? (g ? 'no-block' : null))).to.deep.equal(['m0', 'm1', 'm2', 'm3', null, 'no-block']);
  });

  for (const read of ['findHarnessSession', 'listMessages', 'currentPartVersions', 'currentSessionStates'] as const) {
    it(`C4: a store outage in ${read} raises, never reads as no record`, async () => {
      const s = store(2) as unknown as Record<string, unknown>;
      s[read] = async () => { throw new Error('store down'); };
      const records = new ChatRecords(s as unknown as ChatRecordStore, ALLOW);
      let raised = 0;
      await records.resolve('o1', `chat:${SESSION}`).catch(() => { raised += 1; });
      await records.resolveCitations('o1', [
        { sourceKind: 'indexed', recordId: 'r', blockId: 'b' },
        { sourceKind: 'chat', recordId: `chat:${SESSION}`, blockId: 'b' },
      ]).catch(() => { raised += 1; });
      expect(raised).to.equal(2);
    });
  }

  it('D1: a part appended on every read never fails the record; the settled parts are its blocks', async () => {
    const s = store(2);
    const list = s.listMessages.bind(s);
    let extra = 0;
    s.listMessages = async (...args: Parameters<typeof list>) => {
      extra += 1;
      const rows = await list(...args);
      return [...rows, { dto: { _id: `new${String(extra)}`, sessionId: SESSION, orgId: 'o1', seq: 100 + extra, messageType: 'bot_response', content: 'n' } }];
    };
    const record = await new ChatRecords(s, ALLOW).resolve('o1', `chat:${SESSION}`);
    expect(record?.blocks.map((b) => b.messageId)).to.deep.equal(['m0', 'm1']);
    expect(record?.omitted).to.deep.equal({ unsettled: 1, unreadable: 0 });
  });

  it('D1: a part whose revision the store could not pin on any read is left out and counted; the rest are blocks', async () => {
    const s = store(3);
    const versions = s.currentPartVersions.bind(s);
    s.currentPartVersions = async (org: string, ids: readonly string[]) => {
      const all = await versions(org, ids);
      throw new PartVersionsUnsettledError(all.filter((v) => v.messageId !== 'm1'), ['m1']);
    };
    const record = await new ChatRecords(s, ALLOW).resolve('o1', `chat:${SESSION}`);
    expect(record?.blocks.map((b) => b.messageId)).to.deep.equal(['m0', 'm2']);
    expect(record?.omitted).to.deep.equal({ unsettled: 1, unreadable: 0 });
  });

  it('D3: a part canonical JSON refuses leaves out that block only, counted', async () => {
    const s = store(2);
    const list = s.listMessages.bind(s);
    s.listMessages = async (...args: Parameters<typeof list>) =>
      (await list(...args)).map((r) =>
        r.dto._id === 'm1'
          ? { dto: { ...r.dto, parts: [JSON.parse('{"type":"tool_call","args":{"__proto__":{"a":1}}}') as never] } }
          : r,
      );
    const record = await new ChatRecords(s, ALLOW).resolve('o1', `chat:${SESSION}`);
    expect(record?.blocks.map((b) => b.messageId)).to.deep.equal(['m0']);
    expect(record?.omitted).to.deep.equal({ unsettled: 0, unreadable: 1 });
  });

  it('one snapshot: visibility, rev and kind come from the last state read, not the session row read before the blocks', async () => {
    const s = store(2, { projectId: 'p2', projectVisibility: 'private', rev: 9, sessionType: 'agent' } as never);
    const find = s.findHarnessSession.bind(s);
    s.findHarnessSession = async (...args: Parameters<typeof find>) => {
      const row = (await find(...args))!;
      return { ...row, sessionType: 'chat', session: { ...row.session, projectId: 'p1', projectVisibility: 'project', rev: 4 } };
    };
    const record = await new ChatRecords(s, ALLOW).resolve('o1', `chat:${SESSION}`);
    expect(record).to.deep.include({ projectId: 'p2', projectVisibility: 'private', rev: 9, chatKind: 'agent' });
  });

  describe('CHAT-4: the person and the org decide too', () => {
    const allowance = (mode: 'off' | 'on', off: Record<string, boolean | Error>) =>
      chatMemoryAllowance(
        { read: async () => (mode === 'off' ? MEMORY_OFF : PERSONAL_MEMORY) },
        { memoryOff: async (_org: string, user: string) => { const v = off[user]; if (v instanceof Error) throw v; return v === true; } },
      );

    it("no record when the owner's own switch is off or the org's policy is off; the owner's switch is the one read", async () => {
      expect(await new ChatRecords(store(2), allowance('on', { u1: true })).resolve('o1', `chat:${SESSION}`)).to.equal(null);
      expect(await new ChatRecords(store(2), allowance('off', {})).resolve('o1', `chat:${SESSION}`)).to.equal(null);
      expect(await new ChatRecords(store(2), allowance('on', { u2: true })).resolve('o1', `chat:${SESSION}`)).to.not.equal(null);
      expect(await new ChatRecords(store(2), allowance('on', { u1: true })).head('o1', SESSION)).to.equal(null);
    });

    it('a switch or a policy that cannot be read raises: an outage is never "no record"', async () => {
      const unreadable = [
        allowance('on', { u1: new Error('store down') }),
        chatMemoryAllowance({ read: async () => { throw new Error('config down'); } }, undefined),
      ];
      for (const a of unreadable) {
        let raised = 0;
        await new ChatRecords(store(2), a).resolve('o1', `chat:${SESSION}`).catch(() => { raised += 1; });
        await new ChatRecords(store(2), a).head('o1', SESSION).catch(() => { raised += 1; });
        expect(raised).to.equal(2);
      }
    });

    it("head: a chat record's id and dates without reading its messages", async () => {
      const s = store(3);
      expect(await new ChatRecords(s, ALLOW).head('o1', SESSION)).to.deep.equal({ recordId: `chat:${SESSION}`, createdAt: 5, lastActivityAt: 9 });
      expect(s.pages).to.equal(0);
      expect(await new ChatRecords(store(2, { memoryOn: false }), ALLOW).head('o1', SESSION)).to.equal(null);
      expect(await new ChatRecords(store(2, { temporary: true }), ALLOW).head('o1', SESSION)).to.equal(null);
    });
  });
});
