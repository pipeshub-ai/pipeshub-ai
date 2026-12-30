import { expect } from 'chai';
import type { AudienceDescriptor, PartVersionDto } from '../../../src/libs/repositories/conversation';
import { assertNotLogged, createMockLogger, type MockLogger } from '../../helpers/mock-logger';
import { MemoryPacketService, type PacketVia } from '../../../src/modules/agent-harness/application/memory-packet';
import { MemoryServeGate } from '../../../src/modules/agent-harness/application/memory-serve-gate';
import { AnswerMemoryMarker } from '../../../src/modules/agent-harness/application/answer-memory-marker';
import { answerMark } from '../../../src/modules/agent-harness/domain/memory-answers';
import { contentKeyOf, type PartRow, type PartSpeaker } from '../../../src/modules/agent-harness/domain/memory-parts';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import type { TurnLabel } from '../../../src/modules/agent-harness/domain/turn-labels';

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

const mark = (contentRev: number, question: string, questionRev = 0): unknown => ({
  v: 1,
  contentRev,
  question: { messageId: question, contentRev: questionRev },
});

describe('memory v2 answer passages: an answer is served back only when it drew on nothing and was marked so', () => {
  let chats: Map<string, { audience: AudienceDescriptor; memoryOn: boolean }>;
  let messages: Map<string, Message>;
  let rows: PartRow[];
  let failing: Set<string>;
  let readable: Set<string>;
  let logger: MockLogger;
  let requires: { features: string[] } | undefined;
  const fail = (what: string): void => {
    if (failing.has(what)) throw new Error(`${what} down: secret words`);
  };

  const conversations = {
    currentPartVersions: async (orgId: string, ids: readonly string[]): Promise<PartVersionDto[]> => {
      fail('conversations');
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

  /** A question and its answer in `sessionId`, the answer's row stored with `label` and marked unless told not. */
  const answered = (
    id: string,
    sessionId: string,
    content: string,
    over: { label?: unknown; marked?: boolean; authorId?: string; copies?: Array<{ id: string; sessionId: string; marked: boolean }> } = {},
  ): string => {
    const authorId = over.authorId ?? ALICE;
    messages.set(`${id}-q`, { sessionId, content: `question ${id}`, contentRev: 0, messageType: 'user_query' });
    const answer = (messageId: string, chat: string, marked: boolean): void => {
      messages.set(messageId, {
        sessionId: chat,
        content,
        contentRev: 0,
        messageType: 'bot_response',
        label: 'label' in over ? over.label : NOTHING,
        ...(marked && { memoryServable: mark(0, `${id}-q`) }),
      });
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
                run: { runId, orgId, sessionId: 'run-chat', actorId: ALICE, userMessageKey: 'run-msg', ...(requires !== undefined && { requires }) },
                agentDefinition: null,
              } as never),
      },
      registry: { byContentKeys: async (_org: string, keys: readonly string[]) => rows.filter((r) => keys.includes(r.contentKey)) },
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

  it('an answer given a memory or a passage is refused: its words could outlive that memory\'s erasure', async () => {
    const keys = [
      answered('a1', 'old-chat', 'restates a kept memory', { label: { ...NOTHING, memories: ['mem-1'] } }),
      answered('a2', 'old-chat', 'restates a passage', { label: { ...NOTHING, memories: ['passage:ck:0-10'] } }),
    ];
    expect(await served(keys)).to.deep.equal([]);
  });

  it('an answer without its mark is refused: one from before the switch, a fork\'s unmarked copy, or rewritten since', async () => {
    const unmarked = answered('a1', 'old-chat', 'written before the switch', { marked: false });
    const forked = answered('a2', 'old-chat', 'copied into a fork', { copies: [{ id: 'a2-copy', sessionId: 'old-chat', marked: false }] });
    const rewritten = answered('a3', 'old-chat', 'the answer as it was');
    const row = messages.get('a3');
    if (row) row.memoryServable = mark(1, 'a3-q');
    expect(await served([unmarked, forked, rewritten])).to.deep.equal([]);
    expect(answerMark({ v: 2, contentRev: 0, question: { messageId: 'q', contentRev: 0 } })).to.equal(null);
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
  let reached: boolean;
  let audience: AudienceDescriptor;
  let marks: unknown[];
  let logger: MockLogger;
  let admitted: string | undefined;
  let threaded: boolean;

  const marker = (): AnswerMemoryMarker =>
    new AnswerMemoryMarker({
      executions: {
        unnamedReads: async () => unnamed,
        sessionMemoryReached: async () => reached,
        get: async () => ({ ...run, input: admitted === undefined ? null : { query: admitted } }) as HarnessRun,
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
        markAnswerServable: async (...args) => {
          marks.push(args);
          return true;
        },
      },
      logger,
    });

  beforeEach(() => {
    unnamed = false;
    reached = false;
    audience = privateTo(ALICE);
    marks = [];
    logger = createMockLogger();
    admitted = 'secret question';
    threaded = false;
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
        sessionMemoryReached: async () => false,
        get: async () =>
          ({
            ...run,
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
        markAnswerServable: async (...args) => {
          marks.push(args);
          return true;
        },
      },
      logger,
    });
    expect(await reviewed.mark(run, NOTHING)).to.equal(true);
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

  it('marks the answer with its question\'s revision when its label drew on nothing', async () => {
    expect(await marker().mark(run, NOTHING)).to.equal(true);
    expect(marks).to.deep.equal([[ORG, 'chat', 'run-1', { messageId: 'q1', contentRev: 2 }]]);
    assertNotLogged(logger, 'secret question');
  });

  it('leaves it unmarked for a sourced, memory-bearing, unknown or external label', async () => {
    for (const label of [
      { ...NOTHING, sources: [RECORD] },
      { ...NOTHING, memories: ['passage:ck:0-4'] },
      { complete: false, sources: [] },
      { ...NOTHING, integrity: 'external' as const },
    ]) {
      expect(await marker().mark(run, label)).to.equal(false);
    }
    expect(marks).to.deep.equal([]);
  });

  it('leaves it unmarked when a read went unnamed or the journal cannot say, when memory reached the chat, or it is shared', async () => {
    unnamed = true;
    expect(await marker().mark(run, NOTHING)).to.equal(false);
    unnamed = undefined;
    expect(await marker().mark(run, NOTHING)).to.equal(false);
    unnamed = false;
    reached = true;
    expect(await marker().mark(run, NOTHING)).to.equal(false);
    reached = false;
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
        sessionMemoryReached: async () => false,
        get: async () => null,
      },
      conversations: { currentPartVersions: async () => [], threadTextReached: async () => false, markAnswerServable: async () => true },
      logger,
    });
    failing.markQuietly(run, NOTHING);
    await new Promise((resolve) => setImmediate(resolve));
    expect(logger.warn.getCalls().map((c) => c.args[0])).to.include('memory.answer_mark_failed');
    assertNotLogged(logger, 'secret words');
  });
});
