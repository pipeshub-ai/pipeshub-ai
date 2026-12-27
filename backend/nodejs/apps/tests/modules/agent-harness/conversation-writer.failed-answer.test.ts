import 'reflect-metadata';
import { expect } from 'chai';
import { PgHarnessConversationWriter } from '../../../src/libs/repositories/agent-harness/conversation-writer/pg';
import { ConversationRepository, getConversationRepository, setConversationRepository } from '../../../src/libs/repositories/conversation';
import type { Tx } from '../../../src/libs/repositories/uow';

/**
 * Try again on a failed answer, as the PostgreSQL writer answers a regenerate: the error row a failed run left stands
 * in its answer's place, so a regenerate may name it, and when it is the newest answer its turn is taken back and its
 * question asked again, as today's loop redoes it. The writer's rule runs here over a repository that holds the rows in
 * memory; `conversation-writer.pg.itest.ts` runs the same on PostgreSQL.
 */

const ORG = 'a'.repeat(24);
const SESSION = 'b'.repeat(24);
const TX = {} as Tx;
const ref = { orgId: ORG, sessionId: SESSION };
const id = (n: number): string => n.toString(16).padStart(24, '0');

interface Row {
  _id: string;
  seq: number;
  messageType: string;
  content: string;
  modelInfo?: { chatMode: string };
  attachments?: unknown[];
  answers?: Array<{ questionUuid: string; optionIds: string[] }>;
  parts?: unknown[];
}

const question = (n: number, content: string): Row => ({
  _id: id(n),
  seq: n,
  messageType: 'user_query',
  content,
  modelInfo: { chatMode: 'quick' },
  attachments: [],
});
const row = (n: number, messageType: 'bot_response' | 'error', content: string): Row => ({
  _id: id(n),
  seq: n,
  messageType,
  content,
});

/** The chat's rows, held as the repository would hold them; the writer reads and deletes through it. */
const chat = (rows: Row[], putBy: Array<{ recordId: string; userId: string }> = []): Row[] => {
  const held = [...rows];
  const repository = {
    findLive: async () => null,
    findMessage: async (sessionId: string, orgId: string, messageId: string) =>
      sessionId === SESSION && orgId === ORG ? (held.find((r) => r._id === messageId) ?? null) : null,
    listMessages: async (sessionId: string, q: { orgId: string; limit?: number; order?: 'asc' | 'desc' }) => {
      const mine = sessionId === SESSION && q.orgId === ORG ? [...held] : [];
      mine.sort((a, b) => (q.order === 'desc' ? b.seq - a.seq : a.seq - b.seq));
      return mine.slice(0, q.limit ?? mine.length).map((dto) => ({ dto }));
    },
    whoPutQuestionFiles: async (orgId: string, sessionId: string, messageId: string) =>
      orgId === ORG && sessionId === SESSION && held.some((r) => r._id === messageId) ? putBy : [],
    deleteMessages: async (ids: string[]) => {
      const before = held.length;
      held.splice(0, held.length, ...held.filter((r) => !ids.includes(r._id)));
      return before - held.length;
    },
  };
  setConversationRepository(repository as unknown as ConversationRepository);
  return held;
};

const FAILED = "The AI model's provider isn't responding right now. Please try again in a minute.";

describe('Try again on a failed answer, as the PostgreSQL conversation writer takes it', () => {
  afterEach(() => setConversationRepository());
  const writer = new PgHarnessConversationWriter();

  it("a failed run's error row is an answer a regenerate may name; a question is not", async () => {
    chat([question(1, 'What is the leave policy?'), row(2, 'bot_response', 'Twenty-five days.'), question(3, 'And for contractors?'), row(4, 'error', FAILED)]);
    expect(await writer.findAnswer(ref, id(4), TX), 'the error row').to.not.equal(null);
    expect(await writer.findAnswer(ref, id(2), TX), 'an answer').to.not.equal(null);
    expect(await writer.findAnswer(ref, id(3), TX), 'a question').to.equal(null);
  });

  it("the answer comes with what other models answered to its question, of this organisation's branches", async () => {
    const rowsHeld = chat([question(1, 'Hi'), row(2, 'bot_response', 'Hello.'), question(3, 'Create it'), row(4, 'bot_response', 'Created.')]);
    const held = getConversationRepository();
    let status = 'Complete';
    const branches: Record<string, { from: number; rows: Row[] }> = {
      // Each begins with a copy of what came before its question.
      same: { from: 3, rows: [question(11, 'Hi'), row(12, 'bot_response', 'Hello.'), question(13, 'Create it'), { ...row(14, 'bot_response', 'Me too.'), runId: 'run-b' } as Row] },
      earlier: { from: 1, rows: [question(21, 'Hi'), { ...row(22, 'bot_response', 'Hey.'), runId: 'run-c' } as Row] },
    };
    setConversationRepository({
      ...held,
      findLive: async (scope: { kind: string }) => (scope.kind === 'chat' ? { _id: SESSION, orgId: ORG } : null),
      listBranches: async (...asked: unknown[]) => {
        expect(asked).to.deep.equal([ORG, SESSION, undefined, TX]);
        return Object.entries(branches).map(([_id, { from }]) => ({ _id, orgId: ORG, metadata: { compareFromSeq: from }, status, lastActivityAt: Date.now() }));
      },
      countMessages: async (_id: string, _org: string, q: { maxSeq: number }) => q.maxSeq,
      listMessages: async (
        sessionId: string,
        q: { orgId: string; skip?: number; messageTypes?: string[]; afterSeq?: number; maxSeq?: number },
      ) => {
        if (sessionId === SESSION && q.afterSeq === undefined) return held.listMessages(sessionId, q as never);
        const rows = branches[sessionId]?.rows ?? (await held.listMessages(SESSION, { orgId: q.orgId } as never)).map(({ dto }) => dto as never as Row);
        return rows
          .filter((r) => (q.messageTypes?.includes(r.messageType) ?? true) && r.seq > (q.afterSeq ?? 0) && r.seq <= (q.maxSeq ?? Infinity))
          .slice(q.skip ?? 0)
          .map((dto) => ({ dto }));
      },
    } as unknown as ConversationRepository);
    const answer = await writer.findAnswer(ref, id(4), TX);
    expect(answer?.compared?.map(({ runId }) => runId)).to.deep.equal(['run-b']);
    expect(answer).to.not.have.property('comparing');
    status = 'Inprogress';
    expect(await writer.findAnswer(ref, id(4), TX), 'one that is still answering').to.include({ comparing: true });
    status = 'Complete';

    // Generated again, the question stands in a new row further down; its comparison still counts, until the next question.
    await writer.retractLastAnswer(ref, id(4), TX);
    rowsHeld.push(question(5, 'Create it'), row(6, 'bot_response', 'Created again.'));
    expect((await writer.findAnswer(ref, id(6), TX))?.compared?.map(({ runId }) => runId)).to.deep.equal(['run-b']);
    rowsHeld.push(question(7, 'Thanks'), row(8, 'bot_response', 'Welcome.'));
    expect(await writer.findAnswer(ref, id(8), TX)).to.not.have.property('compared');
  });

  it('the newest answer being a failure, its turn is taken back and its question is asked again', async () => {
    const held = chat([
      question(1, 'What is the leave policy?'),
      row(2, 'bot_response', 'Twenty-five days.'),
      question(3, 'And for contractors?'),
      row(4, 'error', FAILED),
    ]);
    const asked = await writer.retractLastAnswer(ref, id(4), TX);
    expect(asked).to.deep.include({ query: 'And for contractors?', chatMode: 'quick' });
    expect(held.map((r) => r.content)).to.deep.equal(['What is the leave policy?', 'Twenty-five days.']);
    expect(asked, 'no files, nothing to say of them').to.not.have.property('filesPutBy');
  });

  it('the question asked again says whose files it carries, read before its row goes', async () => {
    const putBy = [{ recordId: 'file-1', userId: id(77) }];
    chat([{ ...question(1, 'What does it say?'), attachments: [{ recordId: 'file-1' }] }, row(2, 'error', FAILED)], putBy);
    const asked = await writer.retractLastAnswer(ref, id(2), TX);
    expect(asked).to.deep.include({ attachments: [{ recordId: 'file-1' }], filesPutBy: putBy });
  });

  it('a card reply asked again keeps the option ids it was saved with', async () => {
    const answers = [{ questionUuid: 'card-1', optionIds: ['o2'] }];
    chat([
      question(1, 'Which policy?'),
      row(2, 'bot_response', 'Pick one.'),
      { ...question(3, 'User selections:\n1. "Which policy?" → Travel'), answers },
      row(4, 'error', FAILED),
    ]);
    expect((await writer.retractLastAnswer(ref, id(4), TX))?.answers).to.deep.equal(answers);
    chat([question(1, 'What is the leave policy?'), row(2, 'bot_response', 'Twenty-five days.')]);
    expect(await writer.retractLastAnswer(ref, id(2), TX)).to.not.have.property('answers');
  });

  it('the question asked again says which one it is and who asked it, by any name its row gives', async () => {
    for (const by of ['senderId', 'authorUserId', 'requestedBy'] as const) {
      chat([{ ...question(1, 'What does it say?'), [by]: id(77) }, row(2, 'bot_response', 'This.')]);
      expect(await writer.retractLastAnswer(ref, id(2), TX)).to.deep.include({ questionId: id(1), askedBy: id(77) });
    }
    chat([question(1, 'What does it say?'), row(2, 'bot_response', 'This.')]);
    expect(await writer.retractLastAnswer(ref, id(2), TX)).to.not.have.property('askedBy');
  });

  it('a failure a later answer followed is not the last answer: nothing is taken back', async () => {
    const held = chat([
      question(1, 'What is the leave policy?'),
      row(2, 'error', FAILED),
      question(3, 'And for contractors?'),
      row(4, 'bot_response', 'Ten days.'),
    ]);
    expect(await writer.retractLastAnswer(ref, id(2), TX)).to.equal(null);
    expect(held).to.have.length(4);
  });

  it('the messages added while the answer was written come with the question, taken or not, each with its files', async () => {
    const file = { recordId: 'rec-1', recordName: 'policy.pdf' };
    chat([
      question(1, 'What is the leave policy?'),
      {
        ...row(2, 'error', FAILED),
        parts: [
          { type: 'user_input', content: 'And for contractors?', messageSeq: 1, attachments: [file] },
          { type: 'text', content: 'Ten days.' },
          { type: 'user_input', content: 'And in 2025?', messageSeq: 2, consumed: false },
        ],
      },
    ]);
    expect((await writer.retractLastAnswer(ref, id(2), TX))?.added).to.deep.equal([
      { query: 'And for contractors?', attachments: [file] },
      { query: 'And in 2025?', attachments: [] },
    ]);
  });

  it('an answer nothing was added to has none', async () => {
    chat([question(1, 'What is the leave policy?'), row(2, 'bot_response', 'Twenty-five days.')]);
    expect((await writer.retractLastAnswer(ref, id(2), TX))?.added).to.deep.equal([]);
  });
});
