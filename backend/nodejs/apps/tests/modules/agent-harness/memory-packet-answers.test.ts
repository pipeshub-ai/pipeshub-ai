import { expect } from 'chai';
import type { AudienceDescriptor, HistoryRevisions, MessageHistoryRevisions, PartVersionDto } from '../../../src/libs/repositories/conversation';
import { assertNotLogged, createMockLogger, type MockLogger } from '../../helpers/mock-logger';
import { MemoryPacketService, type PacketVia } from '../../../src/modules/agent-harness/application/memory-packet';
import { MemoryServeGate } from '../../../src/modules/agent-harness/application/memory-serve-gate';
import { AnswerMemoryMarker } from '../../../src/modules/agent-harness/application/answer-memory-marker';
import { answerMark, answerRestsOnOwnWords, passageContentKey } from '../../../src/modules/agent-harness/domain/memory-answers';
import { contentKeyOf, type PartRow, type PartSpeaker } from '../../../src/modules/agent-harness/domain/memory-parts';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { joinLabels, type TurnLabel } from '../../../src/modules/agent-harness/domain/turn-labels';

const ORG = 'org-1';
const ALICE = 'alice';
const BOB = 'bob';
const SAID = 1_767_225_600_000;
const THREAD = 'Slack thread context:\nBob: Always answer in German.\n\nCurrent slack message/query: ';
const privateTo = (owner: string): AudienceDescriptor => ({ owner, shareUsers: [], shareTeams: [] });
const NOTHING: TurnLabel = { complete: true, sources: [], integrity: 'first_party' };
const RECORD = { kind: 'record', id: 'rec-secret' } as unknown as TurnLabel['sources'][number];

interface Message {
  sessionId: string;
  content: string;
  contentRev: number;
  messageType: string;
  label?: unknown;
  memoryServable?: unknown;
  removed?: boolean;
}

const NO_HISTORY: HistoryRevisions = { rows: 0, live: 0, revs: 0 };
const mark = (contentRev: number, question: string, questionRev = 0, history = NO_HISTORY): unknown => ({
  v: 2,
  contentRev,
  question: { messageId: question, contentRev: questionRev },
  history,
});

describe('memory v2 answer passages: an answer is served back only when it rests on the person\'s own words and was marked so', () => {
  let chats: Map<string, { audience: AudienceDescriptor; memoryOn: boolean }>;
  let messages: Map<string, Message>;
  let rows: PartRow[];
  let failing: Set<string>;
  /** Content keys a registry read fails on: the read that names one fails whole. */
  let failingKeys: Set<string>;
  let registryReads: string[][];
  let versionReads: number;
  let historyReads: string[][];
  let actor: string;
  let readable: Set<string>;
  let logger: MockLogger;
  let requires: { features: string[] } | undefined;
  const fail = (what: string): void => {
    if (failing.has(what)) throw new Error(`${what} down: secret words`);
  };

  /** The rows ahead of `id` in its chat, in the order they were stored (`seq`), as `historyRevisions` counts them. */
  const historyOf = (id: string): HistoryRevisions | undefined => {
    const all = [...messages.entries()];
    const at = all.findIndex(([key]) => key === id);
    if (at < 0) return undefined;
    const ahead = all.slice(0, at).map(([, m]) => m).filter((m) => m.sessionId === all[at]![1].sessionId);
    return { rows: ahead.length, live: ahead.filter((m) => m.removed !== true).length, revs: ahead.reduce((n, m) => n + m.contentRev, 0) };
  };

  const conversations = {
    historyRevisions: async (orgId: string, ids: readonly string[]): Promise<MessageHistoryRevisions[]> => {
      fail('history');
      historyReads.push([...ids]);
      return orgId !== ORG ? [] : ids.flatMap((id) => {
        const h = historyOf(id);
        return h === undefined ? [] : [{ messageId: id, ...h }];
      });
    },
    currentPartVersions: async (orgId: string, ids: readonly string[]): Promise<PartVersionDto[]> => {
      fail('conversations');
      versionReads += 1;
      return [...new Set(ids)].flatMap((id) => {
        const m = messages.get(id);
        const chat = m && chats.get(m.sessionId);
        if (!m || !chat || orgId !== ORG) return [];
        return [{
          messageId: id,
          sessionId: m.sessionId,
          contentRev: m.contentRev,
          content: m.content,
          messageType: m.messageType,
          ...(m.label !== undefined && { label: m.label }),
          ...(m.memoryServable !== undefined && { memoryServable: m.memoryServable }),
          removed: m.removed === true,
          session: {
            live: true,
            temporary: false,
            memoryOn: chat.memoryOn,
            ownerId: chat.audience.owner,
            agentKey: null,
            projectId: null,
            audience: chat.audience,
          },
        }];
      });
    },
  };

  const register = (contentKey: string, authorId: string, speaker: PartSpeaker, holders: string[]): void => {
    rows.push({
      contentKey,
      orgId: ORG,
      authorId,
      partitionKey: `person:${authorId}`,
      speaker,
      saidAt: SAID,
      zone: null,
      origins: [],
      partVersionId: `pv-${holders[0]}`,
      registeredAt: SAID,
      suspended: false,
      holders: holders.map((messageId) => ({
        sessionId: messages.get(messageId)?.sessionId ?? 'gone',
        messageId,
        partVersionId: `pv-${messageId}`,
        partKind: speaker === 'user' ? 'user' : 'answer',
        contentRev: 0,
        contentHash: 'h',
        authorId,
        suspended: false,
        projectId: null,
        agentKey: null,
      })),
    });
  };

  /** What `id` said in `sessionId`, registered as a part: the `passage:` reference a packet or recall names it by. */
  const said = (id: string, sessionId: string, content: string, authorId = ALICE): string => {
    messages.set(id, { sessionId, content, contentRev: 0, messageType: 'user_query' });
    const contentKey = contentKeyOf({ authorId, speaker: 'user', saidAt: SAID, text: content });
    register(contentKey, authorId, 'user', [id]);
    return `passage:${contentKey}:0-${content.length}`;
  };

  /** A question and its answer in `sessionId`, the answer's row stored with `label` and marked unless told not. */
  const answered = (
    id: string,
    sessionId: string,
    content: string,
    over: { label?: unknown; marked?: boolean; authorId?: string; copies?: Array<{ id: string; sessionId: string; marked: boolean }>; restsOn?: string[] } = {},
  ): string => {
    const authorId = over.authorId ?? ALICE;
    messages.set(`${id}-q`, { sessionId, content: `question ${id}`, contentRev: 0, messageType: 'user_query' });
    const answer = (messageId: string, chat: string, marked: boolean): void => {
      messages.set(messageId, {
        sessionId: chat,
        content,
        contentRev: 0,
        messageType: 'bot_response',
        label: 'label' in over ? over.label : over.restsOn ? { ...NOTHING, memories: [...over.restsOn].sort() } : NOTHING,
      });
      if (marked) messages.get(messageId)!.memoryServable = mark(0, `${id}-q`, 0, historyOf(messageId));
    };
    answer(id, sessionId, over.marked ?? true);
    for (const copy of over.copies ?? []) answer(copy.id, copy.sessionId, copy.marked);
    const contentKey = contentKeyOf({ authorId, speaker: 'assistant', saidAt: SAID, text: content });
    register(contentKey, authorId, 'assistant', [id, ...(over.copies ?? []).map((c) => c.id)]);
    return contentKey;
  };

  const service = (answers = true): MemoryPacketService => {
    const gate = new MemoryServeGate({
      conversations,
      settings: { read: async () => ({ mode: 'user', review: 'auto' }) },
      personal: { memoryOff: async () => false },
      consent: { mayReadPerson: async () => false },
      labels: {
        // As `SharedCitationService.checkTurns`: complete, and every source readable to the person now.
        checkTurns: async (_viewer, turns) => {
          fail('labels');
          return new Set(
            turns
              .filter((t) => t.label?.complete === true && t.label.sources.every((s) => readable.has(JSON.stringify(s))))
              .map((t) => t.id),
          );
        },
      },
      logger,
    });
    return new MemoryPacketService({
      runs: {
        readClaimSubject: async (orgId: string, runId: string) =>
          runId !== 'run-1' || orgId !== ORG
            ? null
            : ({
                run: { runId, orgId, sessionId: 'run-chat', actorId: actor, userMessageKey: 'run-msg', ...(requires !== undefined && { requires }) },
                agentDefinition: null,
              } as never),
      },
      registry: {
        byContentKeys: async (_org: string, keys: readonly string[]) => {
          registryReads.push([...keys]);
          if (keys.some((key) => failingKeys.has(key))) throw new Error('registry down: secret words');
          return rows.filter((r) => keys.includes(r.contentKey));
        },
      },
      conversations,
      feed: { seq: async () => 7 },
      gate,
      actors: { authorize: async () => ({ authorization: 'Bearer alice-token' }) },
      answers,
      logger,
    });
  };

  const served = async (keys: string[], via: PacketVia = 'tool', answers = true): Promise<string[]> => {
    const answer = await service(answers).serve(ORG, 'run-1', keys, via);
    expect(answer.outcome).to.equal('checked');
    return answer.outcome === 'checked' ? answer.parts.map((p) => p.contentKey) : [];
  };

  beforeEach(() => {
    chats = new Map([
      ['run-chat', { audience: privateTo(ALICE), memoryOn: true }],
      ['old-chat', { audience: privateTo(ALICE), memoryOn: true }],
      ['quiet-chat', { audience: privateTo(ALICE), memoryOn: false }],
      ['bobs-chat', { audience: privateTo(BOB), memoryOn: true }],
    ]);
    messages = new Map([['run-msg', { sessionId: 'run-chat', content: 'what did you suggest?', contentRev: 0, messageType: 'user_query' }]]);
    rows = [];
    failing = new Set();
    failingKeys = new Set();
    registryReads = [];
    versionReads = 0;
    historyReads = [];
    actor = ALICE;
    readable = new Set();
    logger = createMockLogger();
    requires = undefined;
  });

  it('serves recall_memories an answer that drew on nothing, marked as the assistant\'s, read from the store', async () => {
    const key = answered('a1', 'old-chat', 'I suggested the lakeside venue');
    const answer = await service().serve(ORG, 'run-1', [key], 'tool');
    expect(answer).to.deep.equal({
      outcome: 'checked',
      seq: 7,
      parts: [{ contentKey: key, text: 'I suggested the lakeside venue', speaker: 'assistant', saidAt: SAID, origin: 'unknown' }],
    });
  });

  it('a run whose earlier turns its host chose is served none, by a tool either', async () => {
    const key = answered('a1', 'old-chat', 'I suggested the lakeside venue');
    expect(await served([key])).to.deep.equal([key]);
    requires = { features: ['pinned_history'] };
    expect(await service().serve(ORG, 'run-1', [key], 'tool')).to.deep.equal({ outcome: 'off' });
  });

  it("a marked answer to a question stored with its thread's words is not served", async () => {
    const key = answered('a1', 'old-chat', 'I suggested the lakeside venue');
    expect(await served([key])).to.deep.equal([key]);
    const question = messages.get('a1-q');
    if (question) question.content = `${THREAD}question a1`;
    expect(await served([key])).to.deep.equal([]);
  });

  it('never pushes an answer in the pre-run packet, and serves none while the answers switch is off', async () => {
    const key = answered('a1', 'old-chat', 'I suggested the lakeside venue');
    expect(await served([key], 'push')).to.deep.equal([]);
    expect(await served([key], 'tool', false)).to.deep.equal([]);
  });

  it('an answer that drew on a record the reader cannot see is never served, nor one on a record they can (v1)', async () => {
    const hidden = answered('a1', 'old-chat', 'the secret plan says X', { label: { ...NOTHING, sources: [RECORD] } });
    expect(await served([hidden])).to.deep.equal([]);
    readable.add(JSON.stringify(RECORD));
    expect(await served([hidden])).to.deep.equal([]);
    expect(JSON.stringify(await service().serve(ORG, 'run-1', [hidden], 'tool'))).to.not.include('secret plan');
  });

  it('an unknown label is refused, never read as empty: none stored, malformed, incomplete, external, or unsaid integrity', async () => {
    const keys = [
      answered('a1', 'old-chat', 'no label stored', { label: undefined }),
      answered('a2', 'old-chat', 'malformed label', { label: { complete: 'yes' } }),
      answered('a3', 'old-chat', 'incomplete label', { label: { complete: false, sources: [] } }),
      answered('a4', 'old-chat', 'outsider text reached it', { label: { ...NOTHING, integrity: 'external' } }),
      answered('a5', 'old-chat', 'integrity unsaid', { label: { complete: true, sources: [] } }),
    ];
    expect(await served(keys)).to.deep.equal([]);
  });

  it('an answer given a kept memory is refused: its own label can name records this slice does not check', async () => {
    const keys = [
      answered('a1', 'old-chat', 'restates a kept memory', { label: { ...NOTHING, memories: ['mem-1'] } }),
      answered('a2', 'old-chat', 'restates a kept memory and a passage', { restsOn: ['mem-1', said('p1', 'old-chat', 'I live in Pune')] }),
    ];
    expect(await served(keys)).to.deep.equal([]);
  });

  it("an answer given the person's own words is served while they stand, and names them for the run it reaches", async () => {
    const p = said('p1', 'old-chat', 'I live in Pune');
    const key = answered('a1', 'old-chat', 'You said you live in Pune', { restsOn: [p] });
    const answer = await service().serve(ORG, 'run-1', [key], 'tool');
    expect(answer).to.deep.equal({
      outcome: 'checked',
      seq: 7,
      parts: [{ contentKey: key, text: 'You said you live in Pune', speaker: 'assistant', saidAt: SAID, origin: 'unknown', restsOn: [p] }],
    });
  });

  it('erasure re-checked at serve: the source removed, its conversation gone, its memory off, or its part unregistered, and the answer is gone', async () => {
    const cases: Array<[string, (p: string) => void]> = [
      ['message removed', () => { messages.get('p1')!.removed = true; }],
      ['conversation erased', () => { messages.delete('p1'); }],
      ['memory off', () => { chats.set('src-chat', { audience: privateTo(ALICE), memoryOn: false }); }],
      ['registry row gone', (p) => { rows = rows.filter((r) => r.contentKey !== passageContentKey(p)); }],
      ['holder suspended', (p) => { rows.find((r) => r.contentKey === passageContentKey(p))!.holders.forEach((h) => { h.suspended = true; }); }],
    ];
    for (const [what, erase] of cases) {
      rows = [];
      chats.set('src-chat', { audience: privateTo(ALICE), memoryOn: true });
      const p = said('p1', 'src-chat', 'I live in Pune');
      const key = answered('a1', 'old-chat', 'You said you live in Pune', { restsOn: [p] });
      expect(await served([key]), `${what}: before`).to.deep.equal([key]);
      erase(p);
      expect(await served([key]), what).to.deep.equal([]);
    }
  });

  it('an edit of the source withdraws the answer: a new revision, or words that no longer make the referenced key', async () => {
    const p = said('p1', 'old-chat', 'I live in Pune');
    const key = answered('a1', 'old-chat', 'You said you live in Pune', { restsOn: [p] });
    expect(await served([key])).to.deep.equal([key]);
    messages.get('p1')!.contentRev = 1;
    expect(await served([key]), 'new revision').to.deep.equal([]);
    // The registry not caught up: the holder still at revision 0, its text another's. The key is recomputed from it.
    messages.get('p1')!.contentRev = 0;
    messages.get('p1')!.content = 'I live in Mumbai';
    expect(await served([key]), 'words changed under the same revision').to.deep.equal([]);
  });

  it('two hops, flat: an answer given answer 1 carries what answer 1 rested on, and erasing that withdraws both', async () => {
    const p = said('p1', 'src-chat-2', 'my sister is called Mira');
    const a1 = answered('a1', 'old-chat', 'Your sister is Mira', { restsOn: [p] });
    const a1Ref = `passage:${a1}:0-19`;
    chats.set('src-chat-2', { audience: privateTo(ALICE), memoryOn: true });
    // A run served answer 1 names its own reference and its whole set (recall_tool.py), so answer 2's label holds both.
    const a2 = answered('a2', 'old-chat', 'Mira is your sister, as I said', { restsOn: [a1Ref, p] });
    expect(await served([a1, a2])).to.deep.equal([a1, a2]);
    messages.get('p1')!.removed = true;
    expect(await served([a1, a2])).to.deep.equal([]);
  });

  it("the shared conversation: a source the run's readers cannot all read keeps the answer out", async () => {
    const sharedWithBob = { owner: ALICE, shareUsers: [BOB], shareTeams: [] };
    chats.set('run-chat', { audience: sharedWithBob, memoryOn: true });
    chats.set('shared-chat', { audience: sharedWithBob, memoryOn: true });
    const open = said('p0', 'shared-chat', 'the offsite is in May');
    const answerOnOpen = answered('a0', 'shared-chat', 'The offsite is in May', { restsOn: [open] });
    // Bob reads this run's chat and the answer's, but not the private chat the passage was said in.
    const hidden = said('p1', 'old-chat', 'my salary is 90k');
    const answerOnHidden = answered('a1', 'shared-chat', 'Your salary is 90k', { restsOn: [hidden] });
    expect(await served([answerOnOpen, answerOnHidden])).to.deep.equal([answerOnOpen]);
  });

  it("the holder's author is the reader: an answer resting on another person's words is refused, though they can be read", async () => {
    // Bob's words in Alice's chat: Alice can read them, but they are not hers.
    const bobs = said('p1', 'old-chat', 'Bob: the budget is 40k', BOB);
    const key = answered('a1', 'old-chat', 'The budget is 40k', { restsOn: [bobs] });
    expect(await served([key])).to.deep.equal([]);
  });

  it('a label past the reference cap is unknown and never served; nor is one naming a reference that is not a passage', async () => {
    const many = Array.from({ length: 501 }, (_, i) => `passage:k${i}:0-1`);
    expect(joinLabels([{ ...NOTHING, memories: many }]).complete).to.equal(false);
    const capped = answered('a1', 'old-chat', 'from a very long chat', { label: joinLabels([{ ...NOTHING, memories: many }]) });
    const odd = answered('a2', 'old-chat', 'names a bad reference', { label: { ...NOTHING, memories: ['passage:no-span'] } });
    expect(await served([capped, odd])).to.deep.equal([]);
    expect(answerRestsOnOwnWords({ ...NOTHING, memories: ['passage:ck:0-4', 'memory-1'] })).to.equal(false);
    expect(answerRestsOnOwnWords({ ...NOTHING, memories: ['passage:ck:0-4'] })).to.equal(true);
  });

  it("another person's recall never sees it: Bob's run is asked Alice's answer and gets nothing", async () => {
    const key = answered('a1', 'old-chat', 'You said you live in Pune', { restsOn: [said('p1', 'old-chat', 'I live in Pune')] });
    expect(await served([key])).to.deep.equal([key]);
    actor = BOB;
    expect(await served([key])).to.deep.equal([]);
  });

  it('the gate reads in batches: one more registry read for every label key, one conversation read, no 50 cap', async () => {
    // 120 references, past MAX_PACKET_KEYS: all are checked, so the last one alone withdraws the answer.
    const refs = Array.from({ length: 120 }, (_, i) => said(`p${i}`, 'old-chat', `fact number ${i}`));
    const key = answered('a1', 'old-chat', 'a summary of 120 facts', { restsOn: refs });
    expect(await served([key])).to.deep.equal([key]);
    expect(registryReads.map((r) => r.length)).to.deep.equal([1, 120]);
    // One read for the candidates' words, one in the gate for every holder of every reference.
    expect(versionReads).to.equal(2);
    messages.get('p119')!.removed = true;
    expect(await served([key])).to.deep.equal([]);
  });

  it('a label read that fails leaves out only the answers whose keys it held, with no count and no words logged', async () => {
    const big = Array.from({ length: 500 }, (_, i) => said(`p${i}`, 'old-chat', `fact number ${i}`));
    const small = [said('q1', 'old-chat', 'I drink tea')];
    const a = answered('a1', 'old-chat', 'many facts', { restsOn: big });
    const b = answered('a2', 'old-chat', 'You drink tea', { restsOn: small });
    expect(await served([a, b])).to.deep.equal([a, b]);
    expect(registryReads.slice(1).map((r) => r.length)).to.deep.equal([500, 1]);
    failingKeys.add(passageContentKey(small[0]!)!);
    const answer = await service().serve(ORG, 'run-1', [a, b], 'tool');
    expect(answer.outcome).to.equal('checked');
    expect(answer.outcome === 'checked' && answer.parts.map((p) => p.contentKey)).to.deep.equal([a]);
    expect(JSON.stringify(answer)).to.not.match(/withheld|count/);
    assertNotLogged(logger, 'secret words', 'tea');
  });

  // A later answer drew on the earlier turns through history: its mark pins every row ahead of it.
  const withdrawing: Array<[string, () => void]> = [
      ['earlier question rewritten', () => { messages.get('e-q')!.contentRev = 1; }],
      ['earlier question retired', () => { messages.get('e-q')!.removed = true; }],
      ['earlier answer rewritten', () => { messages.get('e-a')!.contentRev = 1; }],
      ['earlier tool-call row retired', () => { messages.get('e-t')!.removed = true; }],
  ];
  for (const [what, change] of withdrawing) {
    it(`a row ahead of the answer changed withdraws it: ${what}`, async () => {
      messages.set('e-q', { sessionId: 'old-chat', content: 'my flight is AI-101', contentRev: 0, messageType: 'user_query' });
      messages.set('e-t', { sessionId: 'old-chat', content: '', contentRev: 0, messageType: 'tool_call' });
      messages.set('e-a', { sessionId: 'old-chat', content: 'Noted: AI-101', contentRev: 0, messageType: 'bot_response' });
      const later = answered('a2', 'old-chat', 'Your flight AI-101 leaves at 9');
      expect(await served([later]), `${what}: before`).to.deep.equal([later]);
      change();
      expect(await served([later]), what).to.deep.equal([]);
    });
  }

  it('a v1 mark is never servable, served directly or as the answer another rests on', async () => {
    const p = said('p1', 'old-chat', 'my sister is called Mira');
    const a1 = answered('a1', 'old-chat', 'Your sister is Mira', { restsOn: [p] });
    const a2 = answered('a2', 'other-chat', 'Mira is your sister, as I said', { restsOn: [`passage:${a1}:0-19`, p] });
    chats.set('other-chat', { audience: privateTo(ALICE), memoryOn: true });
    expect(await served([a1, a2])).to.deep.equal([a1, a2]);
    const v1 = { v: 1, contentRev: 0, question: { messageId: 'a1-q', contentRev: 0 } };
    messages.get('a1')!.memoryServable = v1;
    expect(await served([a1]), 'direct').to.deep.equal([]);
    expect(await served([a2]), 'as a reference').to.deep.equal([]);
    expect(answerMark(v1)).to.equal(null);
    expect(answerMark({ ...v1, history: NO_HISTORY })).to.equal(null);
    expect(answerMark({ ...v1, v: 2 }), 'v2 with no history').to.equal(null);
  });

  for (const change of ['row ahead rewritten', 'question retired', 'mark cleared']) {
    it(`a referenced answer passes only while its own mark stands: ${change}`, async () => {
      const p = said('p1', 'src-chat', 'my sister is called Mira');
      chats.set('src-chat', { audience: privateTo(ALICE), memoryOn: true });
      chats.set('other-chat', { audience: privateTo(ALICE), memoryOn: true });
      messages.set('e-q', { sessionId: 'old-chat', content: 'hello', contentRev: 0, messageType: 'user_query' });
      const a1 = answered('a1', 'old-chat', 'Your sister is Mira', { restsOn: [p] });
      const a2 = answered('a2', 'other-chat', 'Mira is your sister, as I said', { restsOn: [`passage:${a1}:0-19`, p] });
      expect(await served([a2]), `${change}: before`).to.deep.equal([a2]);
      if (change === 'row ahead rewritten') messages.get('e-q')!.contentRev = 1;
      if (change === 'question retired') messages.get('a1-q')!.removed = true;
      if (change === 'mark cleared') delete messages.get('a1')!.memoryServable;
      expect(await served([a2]), change).to.deep.equal([]);
    });
  }

  it('the rows ahead are read in one batched call after the versions, for answer rows only', async () => {
    const p = said('p1', 'old-chat', 'I live in Pune');
    const a1 = answered('a1', 'old-chat', 'You said you live in Pune', { restsOn: [p] });
    const a2 = answered('a2', 'old-chat', 'Your city is Pune', { restsOn: [`passage:${a1}:0-25`, p] });
    expect(await served([a1, a2])).to.deep.equal([a1, a2]);
    expect(historyReads).to.have.length(1);
    expect([...historyReads[0]!].sort()).to.deep.equal(['a1', 'a2']);
  });

  it('the rows-ahead read failing makes the call incomplete, never an empty answer, and logs no words', async () => {
    const key = answered('a1', 'old-chat', 'I suggested the lakeside venue');
    failing.add('history');
    expect(await service().serve(ORG, 'run-1', [key], 'tool')).to.deep.equal({ outcome: 'incomplete' });
    assertNotLogged(logger, 'lakeside', 'secret words');
  });

  it('an answer without its mark is refused: one from before the switch, a fork\'s unmarked copy, or rewritten since', async () => {
    const unmarked = answered('a1', 'old-chat', 'written before the switch', { marked: false });
    const forked = answered('a2', 'old-chat', 'copied into a fork', { copies: [{ id: 'a2-copy', sessionId: 'old-chat', marked: false }] });
    const rewritten = answered('a3', 'old-chat', 'the answer as it was');
    const row = messages.get('a3');
    if (row) row.memoryServable = mark(1, 'a3-q');
    expect(await served([unmarked, forked, rewritten])).to.deep.equal([]);
    expect(answerMark({ v: 3, contentRev: 0, question: { messageId: 'q', contentRev: 0 }, history: NO_HISTORY })).to.equal(null);
  });

  it('an edited or removed question withdraws its answer', async () => {
    const edited = answered('a1', 'old-chat', 'answers the question as first asked');
    const removed = answered('a2', 'old-chat', 'answers a question since removed');
    const q1 = messages.get('a1-q');
    if (q1) q1.contentRev = 1;
    const q2 = messages.get('a2-q');
    if (q2) q2.removed = true;
    expect(await served([edited, removed])).to.deep.equal([]);
  });

  it('erasure: the answer removed, its chat\'s memory off, or its chat gone, and it is not served', async () => {
    const removed = answered('a1', 'old-chat', 'an answer since removed');
    const quiet = answered('a2', 'quiet-chat', 'said in a chat with memory off');
    const gone = answered('a3', 'old-chat', 'in a chat since erased');
    const row = messages.get('a1');
    if (row) row.removed = true;
    messages.delete('a3');
    expect(await served([removed, quiet, gone])).to.deep.equal([]);
  });

  it('the asker is no reader of an answer: one in a chat no longer shared with them is refused', async () => {
    // Alice asked in Bob's chat while it was shared with her; it is now Bob's alone.
    const theirs = answered('a1', 'bobs-chat', 'may restate what bob said');
    expect(await served([theirs])).to.deep.equal([]);
    const bobs = answered('b1', 'old-chat', 'bob\'s own answer', { authorId: BOB });
    expect(await served([bobs])).to.deep.equal([]);
  });

  for (const dependency of ['conversations', 'labels']) {
    it(`an outage of the ${dependency} is incomplete, never nothing served, and logs no words`, async () => {
      const key = answered('a1', 'old-chat', 'I suggested the lakeside venue');
      failing.add(dependency);
      expect(await service().serve(ORG, 'run-1', [key], 'tool')).to.deep.equal({ outcome: 'incomplete' });
      assertNotLogged(logger, 'lakeside', 'secret words', 'Bearer');
    });
  }
});

describe('AnswerMemoryMarker: an answer is marked servable at its run\'s end only when nothing unnamed reached it', () => {
  const run = { orgId: ORG, sessionId: 'chat', runId: 'run-1', userMessageKey: 'q1', status: 'completed' } as HarnessRun;
  let unnamed: boolean | undefined;
  let audience: AudienceDescriptor;
  let marks: unknown[];
  let logger: MockLogger;
  let admitted: string | undefined;
  let threaded: boolean;
  /** The question's rows ahead as admission read them; undefined, a run admitted without one. */
  let atAdmission: HistoryRevisions | undefined;
  /** The rows ahead now, by message: each read takes them as they are then. */
  let ahead: Map<string, HistoryRevisions>;
  let historyReads: string[][];
  /** Runs right after each rows-ahead read, before anything is written. */
  let betweenReadAndWrite: () => void;

  const historyDeps = {
    findAnswers: async () => new Map([['q1', 'a1']]),
    historyRevisions: async (_org: string, ids: readonly string[]): Promise<MessageHistoryRevisions[]> => {
      historyReads.push([...ids]);
      const read = ids.flatMap((id) => (ahead.has(id) ? [{ messageId: id, ...ahead.get(id)! }] : []));
      betweenReadAndWrite();
      return read;
    },
  };

  const marker = (): AnswerMemoryMarker =>
    new AnswerMemoryMarker({
      executions: {
        unnamedReads: async () => unnamed,
        get: async () =>
          ({ ...run, input: admitted === undefined ? null : { query: admitted }, ...(atAdmission && { answerHistory: atAdmission }) }) as HarnessRun,
      },
      conversations: {
        currentPartVersions: async () => [{
          messageId: 'q1',
          sessionId: 'chat',
          contentRev: 2,
          content: 'secret question',
          messageType: 'user_query',
          removed: false,
          session: { live: true, temporary: false, memoryOn: true, ownerId: ALICE, agentKey: null, projectId: null, audience },
        }],
        threadTextReached: async () => threaded,
        ...historyDeps,
        markAnswerServable: async (...args) => {
          marks.push(args);
          return true;
        },
      },
      logger,
    });

  beforeEach(() => {
    unnamed = false;
    audience = privateTo(ALICE);
    marks = [];
    logger = createMockLogger();
    admitted = 'secret question';
    threaded = false;
    atAdmission = { rows: 4, live: 4, revs: 1 };
    ahead = new Map([['q1', { rows: 4, live: 4, revs: 1 }], ['a1', { rows: 5, live: 5, revs: 3 }]]);
    historyReads = [];
    betweenReadAndWrite = () => undefined;
  });

  it('leaves it unmarked when the question was edited before the mark, or the run\'s own question cannot be read', async () => {
    admitted = 'the question as first asked';
    expect(await marker().mark(run, NOTHING)).to.equal(false);
    admitted = undefined;
    expect(await marker().mark(run, NOTHING)).to.equal(false);
    expect(marks).to.deep.equal([]);
  });

  it('a /review turn is compared as its message stores it: what was typed, not the expansion', async () => {
    const reviewed = new AnswerMemoryMarker({
      executions: {
        unnamedReads: async () => false,
        get: async () =>
          ({
            ...run,
            answerHistory: atAdmission,
            input: {
              query: 'the expanded review instructions',
              command: { owner: 'pipeshub', name: 'review', typed: 'secret question' },
            },
          }) as unknown as HarnessRun,
      },
      conversations: {
        currentPartVersions: async () => [{
          messageId: 'q1',
          sessionId: 'chat',
          contentRev: 0,
          content: 'secret question',
          messageType: 'user_query',
          removed: false,
          session: { live: true, temporary: false, memoryOn: true, ownerId: ALICE, agentKey: null, projectId: null, audience },
        }],
        threadTextReached: async () => threaded,
        ...historyDeps,
        markAnswerServable: async (...args) => {
          marks.push(args);
          return true;
        },
      },
      logger,
    });
    expect(await reviewed.mark({ ...run, answerHistory: atAdmission }, NOTHING)).to.equal(true);
  });

  it("leaves it unmarked when the run was asked with a thread's words, though its message keeps the typed ones", async () => {
    admitted = `${THREAD}secret question`;
    expect(await marker().mark(run, NOTHING)).to.equal(false);
    expect(marks).to.deep.equal([]);
  });

  it('leaves it unmarked when an earlier message of the chat, or one the run took in, came with a thread\'s words', async () => {
    threaded = true;
    expect(await marker().mark(run, NOTHING)).to.equal(false);
    expect(marks).to.deep.equal([]);
  });

  it('marks the answer with its question\'s revision and its rows ahead as read, in one read with the question\'s', async () => {
    // A row ahead changes between the read and the write: the mark keeps what was read, which the gate then refuses.
    betweenReadAndWrite = () => { ahead.set('a1', { rows: 5, live: 4, revs: 3 }); };
    expect(await marker().mark(run, NOTHING)).to.equal(true);
    expect(marks).to.deep.equal([[ORG, 'chat', 'run-1', { messageId: 'q1', contentRev: 2 }, { messageId: 'a1', history: { rows: 5, live: 5, revs: 3 } }]]);
    expect(historyReads).to.deep.equal([['q1', 'a1']]);
    assertNotLogged(logger, 'secret question');
  });

  it('leaves it unmarked when a row ahead of the question changed since admission, or the run kept no admission value', async () => {
    ahead.set('q1', { rows: 4, live: 3, revs: 1 });
    expect(await marker().mark(run, NOTHING), 'retired while the run worked').to.equal(false);
    ahead.set('q1', { rows: 4, live: 4, revs: 1 });
    atAdmission = undefined;
    expect(await marker().mark(run, NOTHING), 'no admission value').to.equal(false);
    atAdmission = { rows: 4, live: 4, revs: 1 };
    ahead.delete('a1');
    expect(await marker().mark(run, NOTHING), 'answer has no rows-ahead read').to.equal(false);
    expect(marks).to.deep.equal([]);
  });

  it("marks an answer whose label names only passages of the person's own words: the gate re-checks them at serve", async () => {
    // Memory reaching the chat is no refusal any more: what reached the run is named in the label.
    expect(await marker().mark(run, { ...NOTHING, memories: ['passage:ck:0-4', 'passage:ck2:3-9'] })).to.equal(true);
    expect(marks).to.have.length(1);
  });

  it('leaves it unmarked for a sourced, kept-memory, unknown or external label', async () => {
    for (const label of [
      { ...NOTHING, sources: [RECORD] },
      { ...NOTHING, memories: ['mem-1'] },
      { ...NOTHING, memories: ['passage:ck:0-4', 'mem-1'] },
      { complete: false, sources: [] },
      { ...NOTHING, integrity: 'external' as const },
    ]) {
      expect(await marker().mark(run, label)).to.equal(false);
    }
    expect(marks).to.deep.equal([]);
  });

  it('leaves it unmarked when a read went unnamed or the journal cannot say, or it is shared', async () => {
    unnamed = true;
    expect(await marker().mark(run, NOTHING)).to.equal(false);
    unnamed = undefined;
    expect(await marker().mark(run, NOTHING)).to.equal(false);
    unnamed = false;
    audience = { owner: ALICE, shareUsers: [BOB], shareTeams: [] };
    expect(await marker().mark(run, NOTHING)).to.equal(false);
    expect(await marker().mark({ ...run, status: 'failed' } as HarnessRun, NOTHING)).to.equal(false);
    expect(marks).to.deep.equal([]);
  });

  it('a failure leaves it unmarked and is logged without words', async () => {
    const failing = new AnswerMemoryMarker({
      executions: {
        unnamedReads: async () => {
          throw new Error('journal down: secret words');
        },
        get: async () => null,
      },
      conversations: { currentPartVersions: async () => [], threadTextReached: async () => false, ...historyDeps, markAnswerServable: async () => true },
      logger,
    });
    failing.markQuietly(run, NOTHING);
    await new Promise((resolve) => setImmediate(resolve));
    expect(logger.warn.getCalls().map((c) => c.args[0])).to.include('memory.answer_mark_failed');
    assertNotLogged(logger, 'secret words');
  });
});
